"""Events of a run reach its console and database: per run, and before the listeners stop.

The real coordinator, queues and listener threads; only the database write is a stub.
Every wait has a timeout, so a regression fails instead of hanging.
"""

import threading
import time

import pytest

from adare.backend.events import coordinator, listener, pubsub
from adare.backend.experiment import event_listeners
from adare.backend.experiment.print import flowconsolemanager
from adare.types.stages import ExperimentPreparationStage, VMRunStage
from adarelib.constants import StatusEnum

pytestmark = pytest.mark.unit


class Console:
    """What the console listener needs of a flow console."""

    def __init__(self):
        self.done: list[str] = []
        self.spinners: set[str] = set()

    def exists(self, identifier):
        return identifier in self.spinners

    def log_spinner(self, identifier, **_):
        self.spinners.add(identifier)

    def log_spinner_done(self, identifier, **_):
        self.done.append(identifier)

    def log_finished(self, identifier, **_):
        self.done.append(identifier)


@pytest.fixture
def written(monkeypatch):
    """(run, stage id, finished) of every stage event that reached the database writer."""
    rows: list[tuple] = []

    def write(batch):
        rows.extend((op['data']['ulid'], op['data']['stage_id'], bool(op['data']['stage'].end_time)) for op in batch)

    monkeypatch.setattr(listener, '_execute_db_batch', write)
    monkeypatch.setattr(coordinator, '_stage_coordinator', coordinator.StageEventCoordinator())
    yield rows
    for run in list(event_listeners._listeners):
        event_listeners.stop_event_listeners(run)


def emit(run, stage_id, stage, *, end=False):
    if stage.start_time is None:
        stage.start()
    if end:
        stage.end()
    coordinator.get_stage_coordinator().emit_stage_event(run, stage, stage_id)


def run_with_timeout(function, *args, timeout=10):
    """Call it in a thread; returns how long it took, fails when it does not return in time."""
    started = time.monotonic()
    thread = threading.Thread(target=function, args=args, daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), f'{function.__name__} did not return within {timeout}s'
    return time.monotonic() - started


def test_two_runs_with_the_same_stages_both_get_all_their_events(written):
    stages = {run: ExperimentPreparationStage() for run in ('A', 'B')}
    for run in stages:
        event_listeners.start_event_listeners(run)
        emit(run, f'{run}1', stages[run])
    assert all(event_listeners.flush_events(run, timeout=5) for run in stages)
    for run in stages:
        emit(run, f'{run}1', stages[run], end=True)
    assert all(event_listeners.flush_events(run, timeout=5) for run in stages)

    assert sorted(written) == [('A', 'A1', False), ('A', 'A1', True), ('B', 'B1', False), ('B', 'B1', True)]


def test_a_repeated_event_of_one_run_is_dropped(written):
    event_listeners.start_event_listeners('A')
    stage = ExperimentPreparationStage()
    for _ in range(3):
        emit('A', '1', stage)
    event_listeners.flush_events('A', timeout=5)
    assert written == [('A', '1', False)]


def test_a_run_that_ends_does_not_silence_the_other_one(written):
    for run in ('A', 'B'):
        event_listeners.start_event_listeners(run)
    event_listeners.stop_event_listeners('A')
    emit('B', 'b', VMRunStage(), end=True)
    event_listeners.stop_event_listeners('B')

    assert written == [('B', 'b', True)]


def test_stopping_the_coordinator_publishes_what_is_queued_without_waiting(monkeypatch):
    published = []
    monkeypatch.setattr(pubsub, 'publish', lambda _run, message: published.append(message['stage_id']))
    for attempt in range(3):
        events = coordinator.StageEventCoordinator()
        events.start()
        for number in range(200):
            stage = VMRunStage()
            stage.start()
            events.emit_stage_event('A', stage, f'{attempt}-{number}')
        # It joined its worker while holding the lock the worker needs, and gave up after 5 s
        assert run_with_timeout(events.stop) < 4

    assert published == [f'{attempt}-{number}' for attempt in range(3) for number in range(200)]


def test_an_event_after_the_stop_is_dropped_and_a_restart_works(written):
    events = coordinator.get_stage_coordinator()
    event_listeners.start_event_listeners('A')
    event_listeners.stop_event_listeners('A')
    emit('A', 'late', VMRunStage())
    event_listeners.start_event_listeners('A')
    emit('A', 'new', VMRunStage())
    event_listeners.stop_event_listeners('A')

    assert events is coordinator.get_stage_coordinator()
    assert [row[1] for row in written] == ['new']


def test_flush_waits_for_every_queue_on_the_way(written, monkeypatch):
    """The database queue alone looks empty while the event is still on its way to it."""
    release = threading.Event()
    publish_db = pubsub.publish_db

    def slow_publish(run, message):
        release.wait(5)
        publish_db(run, message)

    monkeypatch.setattr(pubsub, 'publish_db', slow_publish)
    event_listeners.start_event_listeners('A')
    emit('A', '1', VMRunStage())
    assert listener.drain_db_operations(timeout=5)
    assert written == []
    assert not event_listeners.flush_events('A', timeout=0.01)

    release.set()
    assert event_listeners.flush_events('A', timeout=5)
    assert written == [('A', '1', False)]


def test_flush_includes_completions_that_are_held_back(written):
    console = Console()
    flowconsolemanager.add_handler('A', console)
    try:
        event_listeners.start_event_listeners('A')
        stage = VMRunStage()
        emit('A', '1', stage)
        event_listeners.flush_events('A', timeout=5)
        emit('A', '1', stage, end=True)
        assert event_listeners.flush_events('A', timeout=5)
        assert console.done == ['1']
    finally:
        flowconsolemanager.remove_handler('A')


def test_a_stage_event_that_cannot_be_read_does_not_end_the_listener(written):
    event_listeners.start_event_listeners('A')
    good = VMRunStage()
    good.start()
    for data in (
        {'name': 'no such stage'},
        {'msg': 'no name'},
        {**good.to_dict(), 'start_time': 'not a date'},
        good.to_dict(),
    ):
        pubsub.publish_db('A', {'type': 'stage', 'data': data, 'stage_id': 'x'})
    assert event_listeners.flush_events('A', timeout=5)
    assert written == [('A', 'x', False)]


def test_nothing_of_a_run_is_left_after_the_stop(written):
    before = set(threading.enumerate())
    for run in ('A', 'B'):
        event_listeners.start_event_listeners(run)
        emit(run, '1', ExperimentPreparationStage())
        assert event_listeners.stop_event_listeners(run)
        assert event_listeners.stop_event_listeners(run)  # a second call, as after a failed cleanup

    left = {t.name for t in threading.enumerate() if t not in before and not t.name.startswith('EventDB')}
    assert left == set()
    assert not {'A', 'B'} & {*pubsub.cli_queues, *pubsub.db_queues, *event_listeners._listeners}
    assert coordinator.get_stage_coordinator()._processed_events == set()


def test_a_run_without_a_console_does_not_hold_up_the_stop(written, monkeypatch):
    """Its listener notices that there is none at any time, also once the stop waits for the listener."""
    waiting = threading.Event()
    wait = pubsub.wait_until_processed

    def wait_and_tell(*args):
        waiting.set()
        return wait(*args)

    def no_console(_run):
        assert waiting.wait(5)

    monkeypatch.setattr(pubsub, 'wait_until_processed', wait_and_tell)
    monkeypatch.setattr(flowconsolemanager, 'get_handler', no_console)
    event_listeners.start_event_listeners('A', db=False)
    emit('A', '1', ExperimentPreparationStage())
    assert event_listeners.flush_events('A', timeout=2)


def test_without_a_database_only_the_console_listens(written):
    console = Console()
    flowconsolemanager.add_handler('A', console)
    try:
        event_listeners.start_event_listeners('A', db=False)
        emit('A', '1', VMRunStage(status=StatusEnum.FINISHED), end=True)
        assert event_listeners.stop_event_listeners('A')
    finally:
        flowconsolemanager.remove_handler('A')
    assert console.done == ['1']
    assert written == []


def test_only_our_own_console_is_released():
    ours = event_listeners.create_and_start_flow_console('ours', disable_printing=True)
    assert flowconsolemanager.get_handler('ours') is ours
    event_listeners.release_flow_console('ours')
    assert flowconsolemanager.get_handler('ours') is None

    widget = Console()
    flowconsolemanager.add_handler('widget', widget)
    try:
        event_listeners.release_flow_console('widget')
        assert flowconsolemanager.get_handler('widget') is widget
    finally:
        flowconsolemanager.remove_handler('widget')
