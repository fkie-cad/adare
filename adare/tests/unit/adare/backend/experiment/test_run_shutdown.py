"""The end of ``experiment_run``: every event stored, summary complete, nothing left behind.

The real run function, event pipeline, console and project database. The VM and the
steps that need one are stubs, so no guest, server or signal is involved.
"""

import asyncio
import io
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from rich.console import Console
from rich.text import Text

from adare.backend.experiment import run
from adare.backend.experiment.playbook_controller import PlaybookController, PlaybookExecutionResult
from adare.backend.experiment.print import ExperimentFlowConsole, flowconsolemanager
from adare.backend.experiment.stagectxmanager import StageCtxManager
from adare.database.api.environment import EnvironmentDbApi
from adare.database.api.experiment import ExperimentApi
from adare.database.models.global_models import Project
from adare.database.models.project_models import ExperimentRun, StageInRun
from adare.database.reference_manager import reference_manager
from adare.types.playbook import (
    BlockAction,
    CommandAction,
    LoopAction,
    Playbook,
    StopAction,
    VariableCondition,
)
from adare.types.stages import SetupExperimentEnvironmentStage

pytestmark = pytest.mark.unit


class VmDriver:
    """Every lifecycle call of the VM driver does nothing."""

    def __init__(self, failing: str | None = None):
        self.failing = failing

    def __getattr__(self, name):
        async def step(_context, **_kwargs):
            if name == self.failing:
                raise RuntimeError(f'{name} failed')

        step.__name__ = name
        return step


@pytest.fixture
def project(tmp_path, monkeypatch):
    path = tmp_path / 'project'
    path.mkdir()

    def setup(context):
        context.project_directory = SimpleNamespace(path=path)
        context.playbook = SimpleNamespace(settings=SimpleNamespace(forensic_logging=False))
        with StageCtxManager(SetupExperimentEnvironmentStage(), context.experiment_run_ulid):
            pass

    async def execute(context):
        context.execution_result = PlaybookExecutionResult(
            success=True, total_actions=3, successful_actions=3, failed_actions=0, execution_time=0.1, action_results=[]
        )

    async def nothing(_context, **_kwargs):
        pass

    monkeypatch.setattr(run, 'step_setup_experiment_environment', setup)
    monkeypatch.setattr(run, 'step_execute_experiment', execute)
    for step in ('step_validate_integrity', 'step_prepare_run_environment', '_resolve_and_store_test_execution_mode'):
        monkeypatch.setattr(run, step, lambda _context: None)
    for step in (
        'step_start_mcp_server',
        'step_install_and_run_websocket_server',
        'step_connect_websocket',
        'step_execute_installations',
        'step_collect_system_info',
        'step_finalize',
        'step_shutdown_mcp_server',
        'step_shutdown_ws',
    ):
        monkeypatch.setattr(run, step, nothing)
    monkeypatch.setattr(run, '_guest_platform', lambda *_: 'linux')
    monkeypatch.setattr(run, 'get_vm_orchestrator', lambda _context: VmDriver())
    monkeypatch.setattr('adare.backend.system.run_monitor.start_run_monitor', lambda _context: None)
    monkeypatch.setattr('adare.backend.experiment.run_prune.apply_test_run_retention', lambda *_: None)
    with (
        patch('adare.config.database.get_global_database_location', return_value=tmp_path / 'global.db'),
        patch.object(reference_manager, '_global_api', None),
        patch.object(reference_manager, '_cache', {}),
        patch.object(reference_manager, '_cache_timestamps', {}),
    ):
        with EnvironmentDbApi() as db:  # events find their project through the global database
            db._session.add(Project(name='project', path=str(path)))
            db._session.commit()
        yield path


@pytest.fixture
def terminal(monkeypatch):
    """What the console prints."""
    output = io.StringIO()
    init = ExperimentFlowConsole.__init__

    def on_our_terminal(self, *args, **kwargs):
        init(self, *args, **kwargs)
        self.console = Console(file=output, force_terminal=True, highlight=False, width=120, height=50)

    monkeypatch.setattr(ExperimentFlowConsole, '__init__', on_our_terminal)
    return output


async def _run(project, **kwargs):
    return await asyncio.wait_for(run.experiment_run(project, 'exp', 'env', **kwargs), timeout=30)


def stages_of(project) -> dict[str, bool]:
    """Stage name -> whether its end is recorded, of every run in the project."""
    with ExperimentApi(project) as api:
        return {
            (row.experiment_run.id, row.stage.name): row.end_time is not None
            for row in api._session.query(StageInRun).all()
        }


@pytest.mark.asyncio
async def test_a_run_stores_every_stage_and_prints_the_summary(project, terminal):
    before = set(threading.enumerate())
    started = time.monotonic()
    interrupted, _ = await _run(project)
    took = time.monotonic() - started

    assert not interrupted
    stages = stages_of(project)
    assert len(stages) == 6  # preparation with its setup step, VM, installation, execution, cleanup
    assert all(stages.values())

    with ExperimentApi(project) as api:
        (run_id,) = [row.id for row in api._session.query(ExperimentRun).all()]
    # The last tree is the final output; the live ones before it erase themselves
    final = Text.from_ansi(terminal.getvalue()).plain.rsplit('Preparing', 1)[-1]
    assert 'EXPERIMENT COMPLETED SUCCESSFULLY' in final
    assert 'Actions: 3/3 passed' in final
    assert run_id in final

    assert took < 4  # it used to wait 2 + 3 s in any case
    assert flowconsolemanager.get_handler(run_id) is None
    left = {t.name for t in threading.enumerate() if t not in before}
    assert not {name for name in left if name.startswith(('event_listener', 'StageEventCoordinator'))}


@pytest.mark.asyncio
async def test_a_run_that_a_stop_ends_inside_a_loop_is_a_success(project, terminal, monkeypatch):
    """The real controller, events and tally: the short loop is on purpose, not a failure."""
    stop = StopAction(condition=VariableCondition(variable='index', equals=2))
    block = BlockAction(actions=[CommandAction(command='a'), stop, CommandAction(command='b')])
    playbook = Playbook(actions=[LoopAction(times=10, actions=[block]), CommandAction(command='after the loop')])
    client = AsyncMock()
    client.execute_shell.return_value = {'status': 'success', 'returncode': 0}

    async def execute(context):
        controller = PlaybookController(client, playbook=playbook, experiment_run_id=context.experiment_run_ulid)
        context.execution_result = await controller.execute_playbook()

    monkeypatch.setattr(run, 'step_execute_experiment', execute)
    await _run(project)

    assert [call.kwargs['shell_command'] for call in client.execute_shell.await_args_list] == ['a', 'b'] * 2 + ['a']
    final = Text.from_ansi(terminal.getvalue()).plain.rsplit('Preparing', 1)[-1]
    assert 'EXPERIMENT COMPLETED SUCCESSFULLY' in final
    assert 'Actions: 8/8 passed (0 top-level + 8 in a loop of 2/10 iterations)' in final


@pytest.mark.asyncio
async def test_two_runs_at_the_same_time_store_all_their_stages(project, terminal):
    """As the web API runs them: one process, one stage coordinator."""
    await asyncio.gather(_run(project, disable_printing=True), _run(project, disable_printing=True))
    stages = stages_of(project)
    assert len({run_id for run_id, _ in stages}) == 2
    assert len(stages) == 12
    assert all(stages.values())


@pytest.mark.asyncio
async def test_a_failing_cleanup_ends_the_console_too(project, terminal, monkeypatch):
    """The console thread is not a daemon: left running, it keeps the process alive."""
    monkeypatch.setattr(run, 'get_vm_orchestrator', lambda _context: VmDriver(failing='stop_vm'))
    before = set(threading.enumerate())
    try:
        await _run(project)
        consoles = [t for t in threading.enumerate() if t not in before and '_start_live_in_thread' in t.name]
        assert consoles == []
    finally:
        for handler in list(flowconsolemanager.handlers.values()):
            handler.stop()
