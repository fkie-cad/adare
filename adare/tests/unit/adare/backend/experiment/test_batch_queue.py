"""The batch queue: how many runs at once, which failures are repeated, how it stops."""

import json
import logging
import signal
import subprocess
from pathlib import Path

import pytest

from adare.backend.experiment import batch_queue
from adare.backend.experiment.batch_queue import BatchQueue, HostRoom, Job, ProcessLauncher, plan_jobs, summary_dict
from adare.backend.system import capacity
from adare.backend.system.disk_guard import LowDiskSpaceError
from adare.backend.system.host import DiskUsage, HostSnapshot
from adarelib.constants import StatusEnum

GIB = 1024**3


class FakeProcess:
    """Runs for ``seconds`` of the fake clock and then exits with ``code``."""

    def __init__(self, clock, seconds, code):
        self._clock, self._end, self.code = clock, clock.now + seconds, code
        self.signals = []

    def poll(self):
        return self.code if self._clock.now >= self._end else None

    def send_signal(self, number):
        self.signals.append(number)
        self._end, self.code = self._clock.now, 130


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def world(tmp_path):
    """Builds a queue whose runs end as scripted: ``codes[job] = [first attempt, second, ...]``."""

    class World:
        clock = Clock()
        lines: list[str] = []
        started: list[tuple[Job, str]] = []
        processes: list[FakeProcess] = []
        reached_playbook: set[str] = set()  # run ULIDs

        def queue(self, jobs, codes=None, playbook_from_attempt=1, seconds=10, **options):
            self.clock, self.lines, self.started, self.processes = Clock(), [], [], []
            self.reached_playbook = set()
            attempts: dict[Job, int] = {}

            def launch(job, run_ulid, files):
                attempts[job] = attempts.get(job, 0) + 1
                script = (codes or {}).get(job, [0])
                if attempts[job] >= playbook_from_attempt:
                    self.reached_playbook.add(run_ulid)
                self.started.append((job, run_ulid))
                process = FakeProcess(self.clock, seconds, script[min(attempts[job], len(script)) - 1])
                self.processes.append(process)
                return process

            options.setdefault('disk_check', lambda _paths: None)
            return BatchQueue(
                jobs,
                launch,
                tmp_path,
                tmp_path,
                report=self.lines.append,
                started_check=lambda _project, run_ulid: run_ulid in self.reached_playbook,
                sleep=self.clock.sleep,
                clock=self.clock,
                **options,
            )

    return World()


def jobs(count):
    return plan_jobs({'env': ['exp']}, count)


def test_plan_does_one_full_round_after_the_other():
    plan = plan_jobs({'b': ['x'], 'a': ['x', 'y']}, 2)

    assert [str(job) for job in plan] == ['x on a #1', 'y on a #1', 'x on b #1', 'x on a #2', 'y on a #2', 'x on b #2']


def test_never_more_than_the_given_number_at_once(world):
    queue = world.queue(jobs(7), parallel=3)

    summary = queue.run()

    assert queue.peak == 3
    assert summary.successful_runs == 7
    assert summary.exit_code == 0


def test_a_failed_start_is_repeated_and_can_still_pass(world):
    [job] = jobs(1)
    queue = world.queue([job], codes={job: [1, 0]}, playbook_from_attempt=2, parallel=1)

    summary = queue.run()

    assert summary.exit_code == 0
    assert queue.outcomes[0].attempts == 2
    assert queue.outcomes[0].run_ulid == world.started[1][1]
    assert queue.repeated == [(job, world.started[0][1])]


def test_a_start_that_keeps_failing_is_given_up(world):
    [job] = jobs(1)
    queue = world.queue([job], codes={job: [1]}, playbook_from_attempt=99, parallel=1, retries=2)

    summary = queue.run()

    assert len(world.started) == 3
    assert summary.exit_code == 1
    assert 'before the playbook started, 3 time(s)' in queue.outcomes[0].message


def test_a_run_whose_playbook_started_is_never_repeated(world):
    [job] = jobs(1)
    queue = world.queue([job], codes={job: [1, 0]}, parallel=1, retries=5)

    summary = queue.run()

    assert len(world.started) == 1
    assert summary.results[0].status is StatusEnum.FAILED


@pytest.mark.parametrize(('code', 'status'), [(-9, StatusEnum.ERROR), (130, StatusEnum.INTERRUPTED)])
def test_a_killed_or_interrupted_run_is_not_repeated(world, code, status):
    """It is unknown how far such a run got."""
    [job] = jobs(1)
    queue = world.queue([job], codes={job: [code]}, playbook_from_attempt=99, parallel=1)

    queue.run()

    assert len(world.started) == 1
    assert queue.outcomes[0].status is status


def test_a_full_disk_starts_nothing_more_and_lets_the_running_finish(world):
    def disk_check(_paths):
        if len(world.started) >= 2:
            raise LowDiskSpaceError(logging.getLogger('test'), 'less than 10 GiB free')

    queue = world.queue(jobs(5), parallel=2, disk_check=disk_check)

    summary = queue.run()

    assert [r.status for r in summary.results].count(StatusEnum.SUCCESS) == 2
    assert [o.message for o in queue.outcomes].count('Not started: the disk is nearly full') == 3
    assert summary.exit_code == 1


def test_first_interrupt_winds_down_second_forces(world):
    queue = world.queue(jobs(4), parallel=2, seconds=1000)
    original_sleep = world.clock.sleep

    def sleep(seconds):
        original_sleep(seconds)
        if world.clock.now == 3:
            queue.interrupt()

    queue._sleep = sleep
    summary = queue.run()

    assert len(world.started) == 2
    assert [p.signals for p in world.processes] == [[signal.SIGINT], [signal.SIGINT]]
    assert {r.status for r in summary.results} == {StatusEnum.INTERRUPTED}
    assert summary.exit_code == 130


def test_the_second_interrupt_is_passed_on_as_a_termination(world):
    queue = world.queue(jobs(1), parallel=1, seconds=1000)
    queue._start_runs()
    world.processes[0].send_signal = world.processes[0].signals.append  # it ignores the first one
    queue.interrupt()
    queue._forward_signals()
    queue.interrupt()
    queue._forward_signals()
    queue.interrupt()
    queue._forward_signals()

    assert world.processes[0].signals == [signal.SIGINT, signal.SIGTERM]


class NoRoom:
    def fits(self, _environment, _running):
        return False


def test_without_room_one_run_at_a_time_still_goes_on(world):
    queue = world.queue(jobs(3), room=NoRoom())

    summary = queue.run()

    assert queue.peak == 1
    assert summary.successful_runs == 3


# -- room on the host -------------------------------------------------------------------------------


def snapshot(free_ram=64, busy=0.0, free_disk=500):
    return HostSnapshot(
        cpu_count=16,
        cpu_percent=busy,
        load_average=None,
        memory_total_bytes=64 * GIB,
        memory_available_bytes=free_ram * GIB,
        memory_used_bytes=0,
        swap_total_bytes=0,
        swap_used_bytes=0,
        disks=[DiskUsage('/', 4000 * GIB, 0, free_disk * GIB)],
        vms=[],
    )


def room(clock, **host):
    need = capacity.RunNeed(memory_bytes=5 * GIB, cpu_cores=1.0, disk_bytes=2 * GIB, source='measured')
    return HostRoom({'env': need}, snapshot=lambda: snapshot(**host), clock=clock)


def attempts(count, started=0.0):
    from datetime import UTC, datetime

    return [batch_queue.Attempt(job, 1, 'x', None, Path('x'), started, datetime.now(UTC)) for job in jobs(count)]


def test_runs_that_just_started_count_with_what_they_will_need():
    """16 GiB free, about 6 reserved for the host: two runs of 5 GiB do not both fit."""
    clock = Clock()

    assert room(clock, free_ram=16).fits('env', [])
    assert not room(clock, free_ram=16).fits('env', attempts(1))
    clock.now = batch_queue.WARMUP_SECONDS + 1  # by now the host's numbers contain the first run
    assert room(clock, free_ram=16).fits('env', attempts(1))


def test_a_busy_cpu_or_a_full_disk_leaves_no_room():
    clock = Clock()

    assert not room(clock, busy=97.0).fits('env', [])
    assert not room(clock, free_disk=21).fits('env', [])


def test_a_large_disk_that_is_almost_full_by_percent_still_has_room():
    """160 GiB free of 4 TB is 4%: plenty for runs of 2 GiB."""
    assert room(Clock(), free_disk=160).fits('env', attempts(5, started=-1000))


# -- processes and results --------------------------------------------------------------------------


def test_the_child_gets_its_id_options_and_a_long_slot_wait(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        batch_queue.subprocess, 'Popen', lambda command, **options: seen.update(command=command, **options)
    )

    ProcessLauncher(tmp_path, ['--production'], {'EXTRA': '1'})(Job('exp', 'env', 1), 'ULID', tmp_path / 'exp_env_1')

    command = seen['command']
    assert command[command.index('--run-ulid') + 1] == 'ULID'
    assert command[-1] == '--production'
    assert seen['env']['EXTRA'] == '1'
    assert float(seen['env']['ADARE_VM_SLOT_TIMEOUT']) >= 3600
    assert seen['start_new_session'] is True
    assert seen['stdin'] == subprocess.DEVNULL


def test_status_and_message_come_from_the_result_file(world, tmp_path):
    [job] = jobs(1)
    result = {'results': [{'status': 'INCONCLUSIVE', 'error_message': 'unproven'}]}
    (tmp_path / 'exp_env_001_1.json').write_text(json.dumps(result))
    queue = world.queue([job], codes={job: [1]}, parallel=1)

    summary = queue.run()
    data = summary_dict(queue, summary, tmp_path)

    assert summary.results[0].status is StatusEnum.INCONCLUSIVE
    assert data['results'][0]['error_message'] == 'unproven'
    assert data['results'][0]['attempts'] == 1
    assert data['summary']['by_status'] == {'INCONCLUSIVE': 1}


def test_signals_are_restored_after_the_batch(world):
    queue = world.queue(jobs(1), parallel=1)
    before = signal.getsignal(signal.SIGTERM)

    with batch_queue.forwarded_signals(queue):
        signal.raise_signal(signal.SIGTERM)

    assert signal.getsignal(signal.SIGTERM) is before
    assert queue._signals == 1
