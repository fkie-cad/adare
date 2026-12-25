"""Statuses and stages are written once per database file and process, not at every ExperimentApi open."""

import pytest
from sqlalchemy import event

from adare.database.api.base import ProjectDatabaseApi, dispose_engines
from adare.database.api.experiment import ExperimentApi
from adare.database.models.project_models import Stage, Status
from adare.types.stages import Stage as StageType
from adarelib.constants import StatusEnum

pytestmark = pytest.mark.unit


def _seeded(project) -> tuple[int, int]:
    with ProjectDatabaseApi(project) as api:
        return api._session.query(Status).count(), api._session.query(Stage).count()


ALL_ROWS = (len(StatusEnum), len({stage.name for stage in StageType.get_subclasses()}))


def test_a_new_database_gets_every_status_and_stage(tmp_path):
    with ExperimentApi(tmp_path):
        pass
    assert _seeded(tmp_path) == ALL_ROWS


def test_opening_again_does_not_query_them(tmp_path):
    with ExperimentApi(tmp_path) as api:
        statements = []
        event.listen(api.engine, 'before_cursor_execute', lambda _c, _cur, statement, *_: statements.append(statement))
    with ExperimentApi(tmp_path), ExperimentApi(tmp_path):
        pass
    assert statements == []


def test_each_database_file_is_seeded(tmp_path):
    for name in ('a', 'b'):
        with ExperimentApi(tmp_path / name):
            pass
        assert _seeded(tmp_path / name) == ALL_ROWS


@pytest.mark.parametrize('dispose', [dispose_engines, lambda: None], ids=['after dispose_engines', 'behind our back'])
def test_a_deleted_and_recreated_database_is_seeded_again(tmp_path, dispose):
    with ExperimentApi(tmp_path) as api:
        pass
    dispose()
    api.engine.dispose()  # the file must be closable before it is deleted (Windows)
    api.db_path.unlink()

    with ExperimentApi(tmp_path):
        pass
    assert _seeded(tmp_path) == ALL_ROWS


def test_a_failed_seeding_is_repeated(tmp_path, monkeypatch):
    def broken(_session):
        raise RuntimeError('disk full')

    with monkeypatch.context() as patched:
        patched.setattr('adare.database.api.experiment.fixture_stages', broken)
        with pytest.raises(RuntimeError), ExperimentApi(tmp_path):
            pass
    with ExperimentApi(tmp_path):
        pass
    assert _seeded(tmp_path) == ALL_ROWS
