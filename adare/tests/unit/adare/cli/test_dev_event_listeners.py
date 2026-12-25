"""The console of a dev command gets every event, and its listeners end with the command."""

import threading

import pytest

from adare.backend.events import coordinator, listener
from adare.backend.experiment.print import flowconsolemanager
from adare.cli.dev import _helpers
from adare.types.stages import ExperimentPreparationStage

pytestmark = pytest.mark.unit


class Console:
    def __init__(self):
        self.finished: list[str] = []

    def exists(self, _identifier):
        return True

    def log_spinner(self, _identifier, **_):
        pass

    def log_spinner_done(self, identifier, **_):
        self.finished.append(identifier)

    log_finished = log_spinner_done


def dev_command(name: str) -> Console:
    """What `dev start`, `dev resume` and `dev playbook` do around their work, which here is one stage."""
    console = Console()
    flowconsolemanager.add_handler(name, console)
    _helpers._start_event_listeners(name)
    stage = ExperimentPreparationStage()
    stage.start()
    coordinator.get_stage_coordinator().emit_stage_event(name, stage, 'stage')
    stage.end()
    coordinator.get_stage_coordinator().emit_stage_event(name, stage, 'stage')
    flowconsolemanager.remove_handler(name)
    _helpers._stop_event_listeners()
    return console


def test_a_dev_command_shows_every_event_and_leaves_no_thread_behind(monkeypatch):
    monkeypatch.setattr(coordinator, '_stage_coordinator', coordinator.StageEventCoordinator())
    stored = []
    monkeypatch.setattr(listener, '_execute_db_batch', stored.extend)
    before = set(threading.enumerate())
    consoles = []

    def commands():
        consoles.extend(dev_command(name) for name in ('first', 'second'))

    worker = threading.Thread(target=commands, daemon=True)
    worker.start()
    worker.join(timeout=20)

    assert not worker.is_alive()
    assert [console.finished for console in consoles] == [['stage'], ['stage']]
    assert set(threading.enumerate()) - before == set()
    assert stored == [], 'a dev session has no run in the database'


def test_stopping_without_a_start_does_nothing():
    _helpers._stop_event_listeners()
