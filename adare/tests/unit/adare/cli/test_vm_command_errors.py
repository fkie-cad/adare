"""``adare vm list`` / ``vm usage`` / ``vm info``: an error is an exit code and a stderr message, never data."""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from sqlalchemy.exc import OperationalError

from adare.database.exceptions import DatabaseError
from adare.frontend.terminal import vm_cleanup, vm_instances, vm_list
from adare.run import cli

pytestmark = pytest.mark.unit

# command -> the call it makes first
COMMANDS = {
    'list': (vm_list, 'list_all_vms'),
    'usage': (vm_instances, 'get_vm_instance_stats'),
}


def _invoke(command, error, *args):
    module, name = COMMANDS[command]
    with patch.object(module, name, side_effect=error):
        return CliRunner().invoke(cli, ['vm', command, *args])


@pytest.mark.parametrize('command', COMMANDS)
def test_a_database_error_exits_1_with_a_json_document_on_stderr(command):
    result = _invoke(command, DatabaseError(MagicMock(), 'file is not a database'), '--json')

    assert result.exit_code == 1
    assert result.stdout == ''
    error = json.loads(result.stderr)['error']
    assert error['message'] == 'file is not a database'


@pytest.mark.parametrize('command', COMMANDS)
@pytest.mark.parametrize('output', ['rich', 'plain'])
def test_a_database_error_leaves_stdout_empty_in_every_format(command, output):
    result = _invoke(command, DatabaseError(MagicMock(), 'file is not a database'), '--format', output)

    assert result.exit_code == 1
    assert result.stdout == ''
    assert 'file is not a database' in result.stderr


@pytest.mark.parametrize('command', COMMANDS)
def test_an_unexpected_query_error_is_not_reported_as_success(command):
    result = _invoke(command, OperationalError('SELECT', {}, Exception('no such column: x')), '--json')

    assert result.exit_code == 1
    assert result.stdout == ''


def _instance(**overrides):
    values = {
        'id': 'I1',
        'instance_name': 'vm_run_1',
        'status': 'running',
        'vm_id': 'V1',
        'vbox_uuid': None,
        'websocket_port': 1234,
        'current_experiment_run_id': None,
        'base_snapshot_name': None,
        'created_at': datetime(2026, 1, 2, 3, 4, 5),
        'last_used_at': None,
    }
    return SimpleNamespace(**(values | overrides))


@pytest.mark.parametrize('output', ['json', 'rich'])
def test_info_shows_an_instance_that_was_never_used(output):
    api = MagicMock()
    api.__enter__.return_value = api
    api.get_vm_instance_by_id.return_value = _instance()
    api.get_vm_by_id.return_value = None
    with (
        patch('adare.backend.vm.resolve.resolve_vm_target', return_value=SimpleNamespace(kind='instance', id='I1')),
        patch.object(vm_instances, 'VmApi', return_value=api),
    ):
        result = CliRunner().invoke(cli, ['vm', 'info', 'I1', '--format', output])

    assert result.exit_code == 0, result.output
    assert 'vm_run_1' in result.stdout
    if output == 'json':
        assert json.loads(result.stdout)['last_used_at'] is None


def test_the_removal_confirmation_does_not_hide_that_the_vms_are_unknown():
    with (
        patch.object(vm_cleanup, 'get_vms_by_environment', side_effect=DatabaseError(MagicMock(), 'locked')),
        pytest.raises(DatabaseError),
    ):
        vm_cleanup.print_vm_clear_environment_confirmation('E1')
