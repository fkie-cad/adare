"""List commands and databases they cannot read.

A project database that is out of date or broken is skipped and named; the other projects are
still listed. A broken global database is an error, never an empty list.
"""

import json
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner
from tests.unit.adare.webapi.seeded_projects import seeded_fixture  # noqa: F401  (fixture)

from adare.config.database import get_database_location, get_project_database_location
from adare.database.api.base import dispose_engines
from adare.database.migrations.runner import invalidate_cache
from adare.run import cli
from adare.services.show_service import ShowService
from adare.webapi.adapters import result_to_response

pytestmark = pytest.mark.unit


def _drop_migrated_columns(db_path: Path) -> None:
    """A database from an older version: columns that runs and experiments are read with are missing."""
    dispose_engines()
    with sqlite3.connect(db_path) as conn:
        conn.execute('ALTER TABLE experiment DROP COLUMN environment_ids')
        conn.execute('ALTER TABLE experiment_run DROP COLUMN vm_hash')
        conn.execute("DELETE FROM schema_migration WHERE name = 'add_vm_hash_to_experiment_run'")
    conn.close()
    invalidate_cache()


def _overwrite_with_garbage(db_path: Path) -> None:
    dispose_engines()
    for sidecar in db_path.parent.glob(f'{db_path.name}-*'):
        sidecar.unlink()
    db_path.write_bytes(b'garbage' * 1000)
    invalidate_cache()


@pytest.fixture(params=[_drop_migrated_columns, _overwrite_with_garbage], ids=['outdated', 'corrupt'])
def alpha_unreadable(request, seeded):
    request.param(get_project_database_location(seeded.alpha))
    return seeded


@pytest.fixture
def global_unreadable(seeded):
    _overwrite_with_garbage(Path(get_database_location()))
    return seeded


def _columns(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        return [row[1] for row in conn.execute('PRAGMA table_info(experiment_run)')]
    finally:
        conn.close()


@pytest.mark.parametrize('command', ['list_runs', 'list_experiments'])
def test_an_unreadable_project_is_named_and_the_others_are_listed(alpha_unreadable, command):
    result = getattr(ShowService(), command)()

    assert result.success is True
    listed = {getattr(item, 'project_name', None) or getattr(item, 'project', None) for item in result.data}
    assert listed == {'Beta'}
    assert len(result.warnings) == 1
    assert 'Alpha' in result.warnings[0]
    assert 'adare db migrate' in result.warnings[0]


def test_listing_does_not_migrate_the_project_database(seeded):
    db_path = get_project_database_location(seeded.alpha)
    _drop_migrated_columns(db_path)

    ShowService().list_runs()

    assert 'vm_hash' not in _columns(db_path)


def test_a_readable_workspace_has_no_warnings(seeded):
    result = ShowService().list_runs()

    assert {item.project_name for item in result.data} == {'Alpha', 'Beta'}
    assert result.warnings == []


def test_a_run_that_is_not_found_names_the_project_that_was_not_searched(alpha_unreadable):
    result = ShowService().get_run(ulid=alpha_unreadable.run_id)

    assert result.success is False
    assert result.error.code == 'RunNotFoundError'
    assert any('Alpha' in hint for hint in result.error.solutions)


@pytest.mark.parametrize(
    'command', ['list_runs', 'list_projects', 'list_environments', 'list_experiments', 'list_testfunctions']
)
def test_a_broken_global_database_is_an_error(global_unreadable, command):
    result = getattr(ShowService(), command)()

    assert result.success is False
    assert 'database' in result.error.message


@pytest.mark.parametrize('command', ['runs', 'experiment'])
def test_cli_reports_the_skipped_project_on_stderr_only(alpha_unreadable, command):
    result = CliRunner().invoke(cli, [command, 'list', '--json'])

    assert result.exit_code == 0
    document = json.loads(result.stdout)
    assert len(document.pop('warnings')) == 1
    (rows,) = document.values()
    assert len(rows) == 1
    assert 'Alpha' in result.stderr
    assert 'adare db migrate' in result.stderr


@pytest.mark.parametrize('command', ['runs', 'experiment', 'project', 'env'])
def test_cli_exits_1_when_the_global_database_is_broken(global_unreadable, command):
    result = CliRunner().invoke(cli, [command, 'list', '--json'])

    assert result.exit_code == 1
    assert result.stdout == ''
    assert json.loads(result.stderr.splitlines()[-1])['error']['message']


def test_the_web_api_passes_the_warning_on(alpha_unreadable):
    response = result_to_response(ShowService().list_runs())

    assert response['success'] is True
    assert 'Alpha' in response['warnings'][0]
