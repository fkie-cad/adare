"""Every queued event is written, and the run -> project lookup is done once per run."""

import queue
import threading

import pytest

from adare.backend.events import listener
from adare.backend.experiment import database

pytestmark = pytest.mark.unit


class _QueueWithLateProducer(queue.Queue):
    """A producer queues one more operation right after the worker saw the queue empty."""

    producer = None

    def empty(self):
        was_empty = super().empty()
        if was_empty and self.producer is None and threading.current_thread().name.startswith('EventDB'):
            queued = threading.Event()

            def produce():
                self.put_nowait({'type': 'late', 'data': {}})
                queued.set()
                listener._ensure_db_batch_processor()

            self.producer = threading.Thread(target=produce)
            self.producer.start()
            assert queued.wait(5)
        return was_empty


def test_an_operation_queued_while_the_worker_stops_is_written(monkeypatch):
    written = []
    monkeypatch.setattr(listener, '_db_operation_queue', _QueueWithLateProducer())
    monkeypatch.setattr(listener, '_execute_db_batch', lambda batch: written.extend(op['type'] for op in batch))

    listener._queue_db_operation('first')

    assert listener.drain_db_operations(timeout=5)
    assert written == ['first', 'late']


def test_a_malformed_event_does_not_stop_the_writer(monkeypatch):
    queued = []
    events = [
        {'type': 'stage', 'data': {}},
        {'type': 'action', 'data': {}},
        {'type': 'action', 'action_id': 'a1', 'data': {'event_type': 'click_start'}},
    ]
    monkeypatch.setattr(listener, 'subscribe_db', lambda _ulid: iter(events))
    monkeypatch.setattr(listener, '_queue_db_operation', lambda kind, **data: queued.append((kind, data['action_id'])))

    listener.event_listener_db('run')

    assert queued == [('action_event', 'a1')]


class _FakeApi:
    """Project databases as {project path: run ids}; counts the lookups."""

    runs: dict = {}
    opened: list = []

    def __init__(self, project_path):
        self.opened.append(project_path)
        self._ids = self.runs[project_path]
        self._session = self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def query(self, _model):
        return self

    def filter_by(self, id):  # noqa: A002
        self._id = id
        return self

    def first(self):
        return self._id if self._id in self._ids else None


@pytest.fixture
def projects(tmp_path, monkeypatch):
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir()
    b.mkdir()
    monkeypatch.setattr(_FakeApi, 'runs', {a: set(), b: {'run'}})
    monkeypatch.setattr(_FakeApi, 'opened', [])
    monkeypatch.setattr(database, 'ExperimentApi', _FakeApi)
    monkeypatch.setattr(database, '_project_path_by_run', {})
    monkeypatch.setattr(
        'adare.backend.project.database.get_all_projects', lambda: [{'path': str(p)} for p in _FakeApi.runs]
    )
    return a, b


def test_the_project_of_a_run_is_searched_once(projects):
    _, b = projects
    assert [database.find_project_path_by_run_ulid('run') for _ in range(3)] == [b, b, b]
    assert len(_FakeApi.opened) == 2


def test_an_unknown_run_is_searched_again(projects):
    a, _ = projects
    assert database.find_project_path_by_run_ulid('new') is None
    _FakeApi.runs[a].add('new')
    assert database.find_project_path_by_run_ulid('new') == a


def test_a_project_folder_that_is_gone_is_searched_again(projects):
    a, b = projects
    assert database.find_project_path_by_run_ulid('run') == b
    b.rmdir()
    _FakeApi.runs = {a: {'run'}}
    assert database.find_project_path_by_run_ulid('run') == a
