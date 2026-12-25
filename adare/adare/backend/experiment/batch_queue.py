"""Run many experiment runs in parallel, as many at a time as the host can take.

Every run is its own ``adare experiment run`` process, exactly as if it had been typed:
a run that crashes takes no other run with it, and the runs share nothing but the
databases and the VM slots. The queue

* starts a run only when CPU, RAM and disk have room for it (or up to a fixed number),
* repeats a run that failed *before its playbook started*, because nothing of the
  experiment had happened yet; a run whose playbook started is never repeated,
* stops starting runs when the disk is nearly full, and lets the running ones finish.

Each run's output goes to ``<project>/.adare/batches/<time>/``.
"""

import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import ulid

from adare.backend.experiment.batch_runner import BatchRunSummary, ExperimentResult
from adare.backend.system import capacity
from adare.backend.system.disk_guard import LowDiskSpaceError, ensure_free_disk, min_free_bytes
from adare.backend.system.host import HostSnapshot, host_snapshot, state_directories
from adare.backend.vm.slots import SLOT_TIMEOUT_ENV, max_vm_slots, slot_timeout
from adarelib.constants import StatusEnum

log = logging.getLogger(__name__)

POLL_SECONDS = 1.0
#: A VM needs about this long until its memory and CPU use show up in the host's numbers.
WARMUP_SECONDS = 120.0
#: Other adare processes may hold VM slots: a queued run waits for one instead of failing.
CHILD_SLOT_TIMEOUT = 6 * 3600.0
EXIT_FAILED = 1
EXIT_INTERRUPTED = 130


@dataclass(frozen=True)
class Job:
    """One run to do."""

    experiment: str
    environment: str
    repeat: int  # 1-based

    def __str__(self) -> str:
        return f'{self.experiment} on {self.environment} #{self.repeat}'


@dataclass
class Attempt:
    """One started process of a job."""

    job: Job
    number: int  # 1-based
    run_ulid: str
    process: Any  # subprocess.Popen, or a stand-in with poll() and send_signal()
    files: Path  # output files share this stem
    started: float
    started_at: datetime


@dataclass
class Outcome:
    """How a job ended."""

    job: Job
    status: StatusEnum
    attempts: int
    run_ulid: str | None = None
    message: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None

    def as_result(self) -> ExperimentResult:
        duration = self.ended_at - self.started_at if self.started_at and self.ended_at else timedelta()
        return ExperimentResult(
            environment=self.job.environment,
            experiment=self.job.experiment,
            status=self.status,
            duration=max(duration, timedelta()),
            error_message=self.message,
            run_ulid=self.run_ulid,
            start_time=self.started_at,
            end_time=self.ended_at,
        )


def plan_jobs(combinations: dict[str, list[str]], repeat: int) -> list[Job]:
    """All jobs, one full round after the other: an aborted batch still covers every combination."""
    return [
        Job(experiment, environment, round_number)
        for round_number in range(1, repeat + 1)
        for environment, experiments in sorted(combinations.items())
        for experiment in experiments
    ]


class Room(Protocol):
    """Decides whether the host can take one more run."""

    def fits(self, environment: str, running: list[Attempt]) -> bool: ...


class HostRoom:
    """Room by free CPU, RAM and disk, and what a run of each environment is known to need."""

    def __init__(
        self,
        needs: dict[str, capacity.RunNeed],
        snapshot: Callable[[], HostSnapshot] = host_snapshot,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._needs = needs
        self._snapshot = snapshot
        self._clock = clock

    @classmethod
    def for_environments(cls, names: Iterable[str]) -> 'HostRoom':
        from adare.database.api.environment import EnvironmentDbApi
        from adare.database.api.system import SystemDbApi

        needs = {}
        with EnvironmentDbApi() as environments, SystemDbApi() as usage:
            for name in set(names):
                environment = environments.get_current_environment(name)
                vm = environment.vm if environment else None
                platform = vm.osinfo.platform if vm and vm.osinfo else None
                measured = usage.run_usage(name, limit=capacity.MEASURED_RUNS)
                needs[name] = capacity.measured_need(measured, capacity.configured_need(platform))
        return cls(needs)

    def _need(self, environment: str) -> capacity.RunNeed:
        return self._needs.get(environment) or capacity.configured_need(None)

    def fits(self, environment: str, running: list[Attempt]) -> bool:
        host = self._snapshot()
        room = capacity.headroom(host)
        memory, cores = float(room.memory_bytes), room.cpu_cores
        # The capacity page keeps 5% of the disk free, on a large disk far more than runs need
        free = min((disk.free_bytes for disk in host.disks), default=0)
        disk = free - max(min_free_bytes(), capacity.MIN_DISK_RESERVE)
        now = self._clock()
        for attempt in running:
            need = self._need(attempt.job.environment)
            disk -= need.disk_bytes  # its overlay may still grow
            if now - attempt.started < WARMUP_SECONDS:
                memory -= need.memory_bytes
                cores -= need.cpu_cores
        need = self._need(environment)
        fits = memory >= need.memory_bytes and cores >= need.cpu_cores and disk >= need.disk_bytes
        log.debug(
            f"Room for {environment}: {fits} (RAM {memory / capacity.GIB:.1f} GiB, {cores:.1f} cores, "
            f"disk {disk / capacity.GIB:.1f} GiB; needs {need})"
        )
        return fits


def playbook_started(project_path: Path, run_ulid: str) -> bool:
    """True if the run got as far as its playbook."""
    from adare.database.api.experiment import ExperimentApi
    from adare.database.models.project_models import Stage, StageInRun
    from adare.types.stages import ExperimentRunStage

    with ExperimentApi(project_path) as api:
        query = (
            api._session.query(StageInRun.id)
            .join(Stage, Stage.id == StageInRun.stage_id)
            .filter(StageInRun.run_id == run_ulid, Stage.name == ExperimentRunStage.name)
        )
        return query.first() is not None


@dataclass
class ProcessLauncher:
    """Starts ``adare experiment run`` for a job."""

    project_path: Path
    run_options: list[str] = field(default_factory=list)  # further options of `experiment run`
    extra_env: dict[str, str] = field(default_factory=dict)

    def command(self, job: Job, run_ulid: str, files: Path) -> list[str]:
        return [
            sys.executable,
            '-c',
            'from adare.run import main; main()',
            '--output-file',
            str(files.with_suffix('.json')),
            'experiment',
            'run',
            job.experiment,
            '-e',
            job.environment,
            '--project',
            str(self.project_path),
            '--run-ulid',
            run_ulid,
            *self.run_options,
        ]

    def __call__(self, job: Job, run_ulid: str, files: Path) -> subprocess.Popen:
        environment = os.environ | {SLOT_TIMEOUT_ENV: str(max(slot_timeout(), CHILD_SLOT_TIMEOUT))} | self.extra_env
        with files.with_suffix('.log').open('wb') as output:
            return subprocess.Popen(
                self.command(job, run_ulid, files),
                cwd=self.project_path,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,  # Ctrl-C reaches the runs through the queue only, once per press
            )


def _saved_result(files: Path) -> tuple[StatusEnum | None, str | None]:
    """Status and message the run wrote to its result file; (None, None) if it wrote none."""
    try:
        result = json.loads(files.with_suffix('.json').read_text())['results'][0]
        return StatusEnum[result['status']], result.get('error_message')
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None, None


def _last_error_line(files: Path) -> str | None:
    """The error a run printed when it ended with an exception."""
    try:
        lines = files.with_suffix('.log').read_text(errors='replace').splitlines()
    except OSError:
        return None
    marked = [line.strip() for line in lines if line.lstrip().lower().startswith('error')]
    return marked[-1][:300] if marked else None


class BatchQueue:
    """Works through the jobs; see the module description."""

    def __init__(
        self,
        jobs: list[Job],
        launch: Callable[[Job, str, Path], Any],
        project_path: Path,
        output_dir: Path,
        *,
        parallel: int | None = None,
        retries: int = 1,
        room: Room | None = None,
        report: Callable[[str], None] = log.info,
        started_check: Callable[[Path, str], bool] = playbook_started,
        disk_check: Callable[[list[Path]], None] = ensure_free_disk,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        """``parallel`` runs at most that many at once; None starts as many as ``room`` allows."""
        self._total = len(jobs)
        self._queue: deque[tuple[Job, int]] = deque((job, 1) for job in jobs)
        self._launch = launch
        self._project_path = project_path
        self._output_dir = output_dir
        self._limit = parallel or max_vm_slots()
        self._room = None if parallel else room
        self._retries = retries
        self._report = report
        self._playbook_started = started_check
        self._disk_check = disk_check
        self._sleep = sleep
        self._clock = clock
        self._running: list[Attempt] = []
        self._signals = 0
        self._signals_sent = 0
        self.outcomes: list[Outcome] = []
        self.repeated: list[tuple[Job, str]] = []  # failed starts that were done again: (job, run ULID)
        self.peak = 0

    # -- control -------------------------------------------------------------------------------

    def interrupt(self) -> None:
        """First call: no new runs, the running ones wind down. Second: they destroy their VMs."""
        self._signals += 1

    def run(self) -> BatchRunSummary:
        """Work until every job is done or given up."""
        begin = self._clock()
        while self._queue or self._running:
            self._forward_signals()
            self._collect()
            self._start_runs()
            if self._queue or self._running:
                self._sleep(POLL_SECONDS)
        return BatchRunSummary(
            results=[outcome.as_result() for outcome in self.outcomes],
            total_combinations=self._total,
            total_duration=timedelta(seconds=self._clock() - begin),
        )

    def _forward_signals(self) -> None:
        if self._signals_sent >= min(self._signals, 2):
            return
        self._signals_sent += 1
        if self._signals_sent == 1:
            self._report(f'Stopping: {len(self._running)} running, {len(self._queue)} not started. Again to force.')
            self._give_up(StatusEnum.INTERRUPTED, 'Not started: the batch was interrupted')
        else:
            self._report('Forcing the running VMs off')
        for attempt in self._running:
            with contextlib.suppress(ProcessLookupError):
                attempt.process.send_signal(signal.SIGINT if self._signals_sent == 1 else signal.SIGTERM)

    def _give_up(self, status: StatusEnum, message: str) -> None:
        """End every waiting job without running it."""
        while self._queue:
            job, number = self._queue.popleft()
            self.outcomes.append(Outcome(job, status, attempts=number - 1, message=message))

    # -- starting ------------------------------------------------------------------------------

    def _start_runs(self) -> None:
        while self._queue and len(self._running) < self._limit:
            job, number = self._queue[0]
            try:
                self._disk_check([self._project_path / 'run', *state_directories()])
            except LowDiskSpaceError as e:
                self._report(f'No further runs are started: {e}')
                self._give_up(StatusEnum.ERROR, 'Not started: the disk is nearly full')
                return
            # With nothing running, one run is always tried: waiting would not free anything
            if self._running and self._room and not self._room.fits(job.environment, self._running):
                return
            self._queue.popleft()
            self._start(job, number)

    def _start(self, job: Job, number: int) -> None:
        run_ulid = str(ulid.ULID())
        files = self._output_dir / f'{job.experiment}_{job.environment}_{job.repeat:03d}_{number}'
        process = self._launch(job, run_ulid, files)
        self._running.append(Attempt(job, number, run_ulid, process, files, self._clock(), datetime.now(UTC)))
        self.peak = max(self.peak, len(self._running))
        again = f', attempt {number}' if number > 1 else ''
        self._report(f'started  {job}{again} ({len(self._running)} running, {len(self._queue)} waiting)')

    # -- finishing -----------------------------------------------------------------------------

    def _collect(self) -> None:
        for attempt in list(self._running):
            code = attempt.process.poll()
            if code is not None:
                self._running.remove(attempt)
                self._finish(attempt, code)

    def _finish(self, attempt: Attempt, code: int) -> None:
        job = attempt.job
        seconds = self._clock() - attempt.started
        if self._failed_to_start(attempt, code):
            message = _last_error_line(attempt.files) or 'see the output file'
            if attempt.number <= self._retries:
                self.repeated.append((job, attempt.run_ulid))
                self._queue.append((job, attempt.number + 1))
                self._report(f'again    {job}: failed before the playbook started after {seconds:.0f} s ({message})')
                return
            message = f'Failed before the playbook started, {attempt.number} time(s): {message}'
            status = StatusEnum.FAILED
        else:
            status, message = self._status(attempt, code)
        self.outcomes.append(
            Outcome(job, status, attempt.number, attempt.run_ulid, message, attempt.started_at, datetime.now(UTC))
        )
        done = len(self.outcomes)
        self._report(f'{status.name.lower():<8} {job} after {seconds:.0f} s ({done}/{self._total} done)')

    def _failed_to_start(self, attempt: Attempt, code: int) -> bool:
        """Only a run that ended by itself counts: after a crash it is unknown how far it got."""
        if code != EXIT_FAILED or self._signals:
            return False
        return not self._playbook_started(self._project_path, attempt.run_ulid)

    @staticmethod
    def _status(attempt: Attempt, code: int) -> tuple[StatusEnum, str | None]:
        if code == 0:
            return StatusEnum.SUCCESS, None
        if code == EXIT_INTERRUPTED:
            return StatusEnum.INTERRUPTED, 'Interrupted'
        if code < 0:
            return StatusEnum.ERROR, f'The run was killed by signal {-code}'
        status, message = _saved_result(attempt.files)
        return status or StatusEnum.FAILED, message or _last_error_line(attempt.files)


@contextlib.contextmanager
def forwarded_signals(queue: BatchQueue):
    """Ctrl-C, SIGTERM and SIGHUP stop the batch in order instead of leaving runs behind."""
    names = [s for s in ('SIGINT', 'SIGTERM', 'SIGHUP') if hasattr(signal, s)]
    previous = {getattr(signal, s): signal.signal(getattr(signal, s), lambda *_: queue.interrupt()) for s in names}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def summary_dict(queue: BatchQueue, summary: BatchRunSummary, output_dir: Path) -> dict[str, Any]:
    """The batch result as written to ``summary.json`` and printed with ``--json``."""
    data = summary.to_dict()
    for entry, outcome in zip(data['results'], queue.outcomes, strict=True):
        entry['repeat'] = outcome.job.repeat
        entry['attempts'] = outcome.attempts
    data['summary']['most_at_once'] = queue.peak
    data['summary']['by_status'] = dict(Counter(outcome.status.name for outcome in queue.outcomes))
    data['repeated_starts'] = [
        {'experiment': job.experiment, 'environment': job.environment, 'repeat': job.repeat, 'run_ulid': run}
        for job, run in queue.repeated
    ]
    data['output_dir'] = str(output_dir)
    return data
