"""Stopping or removing a dev session: the row goes only when the VM is really gone."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from adare.core.dto.devmode import DevSessionCleanupRequest, DevSessionListRequest, DevSessionStopRequest
from adare.services.devmode.session_management import SessionManagementMixin

pytestmark = pytest.mark.unit


@pytest.fixture
def service():
    service = SessionManagementMixin.__new__(SessionManagementMixin)
    service._manager = MagicMock()
    service._manager._sessions = {}
    service._manager.get_or_restore_session = AsyncMock(return_value=None)
    service._manager.get_session.return_value = None
    service._db_api = MagicMock()
    service._db_api.session_exists.return_value = True
    row = MagicMock(session_id='s1', status='running', vm_name='vm-1', project_path='/p')
    service._db_api.get_session.return_value = row
    service._db_api.list_sessions.return_value = [row]
    return service


def _remove(service):
    return service.stop_session(DevSessionStopRequest(session_id='s1', remove_resources=True))


def _loaded(service, failures):
    session = MagicMock(stop_and_remove=AsyncMock(return_value=failures))
    service._manager.load_session_for_cleanup = AsyncMock(return_value=session)


def _in_memory(service, failures):
    service._manager._sessions = {'s1': MagicMock()}
    service._manager.stop_and_remove_session = AsyncMock(return_value=failures)


@pytest.mark.parametrize('arrange', [_loaded, _in_memory])
def test_a_failed_removal_fails_and_keeps_the_row(service, arrange):
    arrange(service, ['VM removal failed: disk busy'])

    result = _remove(service)

    assert result.success is False
    assert result.error.code == 'SESSION_REMOVE_FAILED'
    assert 'disk busy' in result.error.message
    assert any('adare dev remove' in hint for hint in result.error.solutions)
    service._db_api.delete_session.assert_not_called()


@pytest.mark.parametrize('arrange', [_loaded, _in_memory])
def test_a_complete_removal_deletes_the_row(service, arrange):
    arrange(service, [])

    assert _remove(service).success is True
    service._db_api.delete_session.assert_called_once_with('s1')


def test_a_session_that_cannot_be_loaded_is_removed_when_its_vm_is_gone(service):
    service._manager.load_session_for_cleanup = AsyncMock(return_value=None)

    with patch.object(service, '_session_vm_alive', return_value=False):
        assert _remove(service).success is True

    service._db_api.delete_session.assert_called_once_with('s1')


@pytest.mark.parametrize('alive', [True, None])
def test_a_session_that_cannot_be_loaded_is_kept_while_its_vm_may_run(service, alive):
    """E.g. libvirtd is down: the row is the only pointer to the VM."""
    service._manager.load_session_for_cleanup = AsyncMock(return_value=None)

    with patch.object(service, '_session_vm_alive', return_value=alive):
        result = _remove(service)

    assert result.success is False
    assert result.error.code == 'SESSION_REMOVE_FAILED'
    assert 'vm-1' in result.error.message
    service._db_api.delete_session.assert_not_called()


@pytest.mark.parametrize('alive', [True, None])
def test_stop_fails_when_the_session_cannot_be_restored_but_its_vm_may_run(service, alive):
    with patch.object(service, '_session_vm_alive', return_value=alive):
        result = service.stop_session(DevSessionStopRequest(session_id='s1'))

    assert result.success is False
    assert result.error.code == 'SESSION_STOP_FAILED'
    service._db_api.update_session_status.assert_not_called()


@pytest.mark.parametrize(('status', 'alive'), [('running', False), ('stopped', None)])
def test_stopping_an_already_stopped_session_succeeds(service, status, alive):
    service._db_api.get_session.return_value.status = status

    with patch.object(service, '_session_vm_alive', return_value=alive):
        assert service.stop_session(DevSessionStopRequest(session_id='s1')).success is True

    service._db_api.update_session_status.assert_called_once_with('s1', 'stopped')


@pytest.mark.parametrize(('alive', 'status'), [(False, 'stopped'), (None, 'running'), (True, 'running')])
def test_list_marks_a_session_stopped_only_when_its_vm_is_known_to_be_gone(service, alive, status):
    with patch.object(service, '_session_vm_alive', return_value=alive):
        (item,) = service.list_sessions(DevSessionListRequest()).data

    assert item.status == status
    assert item.vm_running is (alive is True)
    assert service._db_api.update_session_status.called is (alive is False)


def test_cleanup_leaves_a_session_alone_when_its_vm_state_is_unknown(service):
    with patch.object(service, '_session_vm_alive', return_value=None):
        data = service.cleanup_stale_sessions(DevSessionCleanupRequest()).data

    assert data.sessions_reconciled == 0
    assert data.sessions_left_running == 1
    service._db_api.update_session_status.assert_not_called()


def test_an_unreadable_environment_table_makes_the_vm_state_unknown(service):
    with patch(
        'adare.services.devmode.session_management.environment_database.resolve_environment_identifier',
        side_effect=OSError('locked'),
    ):
        assert service._session_vm_alive(service._db_api.get_session('s1')) is None
