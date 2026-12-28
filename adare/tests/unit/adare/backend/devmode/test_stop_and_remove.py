"""Removing a dev session reports what could not be removed instead of only logging it."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from adare.backend.devmode.manager import DevModeSessionManager
from adare.backend.devmode.session import DevModeSession, lifecycle
from adare.backend.experiment.runctx import ExperimentRunCtx

pytestmark = pytest.mark.unit

VM = 'vm_run_1'


@pytest.fixture
def disk_dir(tmp_path):
    path = tmp_path / 'disks'
    path.mkdir()
    return path


@pytest.fixture
def session(tmp_path, disk_dir):
    session = DevModeSession(session_id='s1', project_path=tmp_path, environment_name='env')
    ctx = MagicMock(spec=ExperimentRunCtx)
    ctx.client = None
    ctx.mcp_server = None
    ctx.vm = MagicMock()
    ctx.vm_name = VM
    ctx.experiment_run_ulid = 's1'
    ctx.experiment_run_directory = MagicMock(path=tmp_path / 'run')
    session.experiment_ctx = ctx
    session.vm_manager = MagicMock(hypervisor_type='qemu', stop_vm=AsyncMock())
    session._cleanup_snapshots = AsyncMock()
    with (
        patch.object(lifecycle, 'StageCtxManager', MagicMock()),
        patch('adare.backend.experiment.run.step_remove_fake_experiment_run'),
        patch('adare.hypervisor.qemu.mixins.configuration.get_qemu_disk_dir', return_value=disk_dir),
    ):
        yield session


@pytest.fixture
def remove_vm():
    with patch('adare.backend.vm.run_instances.remove_qemu_run_instance') as remove:
        yield remove


def _vm_states(*states):
    return patch.object(lifecycle, 'vm_running_state', side_effect=list(states))


@pytest.mark.asyncio
async def test_a_complete_removal_reports_no_failures(session, remove_vm):
    with _vm_states(True, False):
        assert await session.stop_and_remove() == []

    remove_vm.assert_called_once_with(VM)
    assert session.is_running is False


@pytest.mark.asyncio
async def test_a_removal_error_is_reported(session, remove_vm):
    remove_vm.side_effect = OSError('disk busy')

    with _vm_states(False, False):
        failures = await session.stop_and_remove()

    assert len(failures) == 1
    assert 'disk busy' in failures[0]


@pytest.mark.asyncio
async def test_a_disk_the_helper_could_not_delete_is_reported(session, remove_vm, disk_dir: Path):
    """The file helper only logs an undeletable overlay, so the result is checked."""
    (disk_dir / f'{VM}-overlay-1.qcow2').touch()
    (disk_dir / 'other_run_2-overlay-1.qcow2').touch()

    with _vm_states(False, False):
        failures = await session.stop_and_remove()

    assert len(failures) == 1
    assert f'{VM}-overlay-1.qcow2' in failures[0]


@pytest.mark.asyncio
async def test_a_vm_that_still_runs_is_reported(session, remove_vm):
    with _vm_states(True, True):
        failures = await session.stop_and_remove()

    assert len(failures) == 1
    assert 'still running' in failures[0]


@pytest.mark.asyncio
async def test_disks_are_kept_when_the_vm_state_is_unknown(session, remove_vm):
    """Without libvirt the VM cannot be stopped; deleting its disks under it would be worse."""
    with _vm_states(None):
        failures = await session.stop_and_remove()

    remove_vm.assert_not_called()
    assert len(failures) == 1


@pytest.mark.asyncio
async def test_a_failed_checkpoint_cleanup_is_reported_and_the_vm_still_removed(session, remove_vm):
    session._cleanup_snapshots.side_effect = OSError('no space')

    with _vm_states(False, False):
        failures = await session.stop_and_remove()

    remove_vm.assert_called_once_with(VM)
    assert len(failures) == 1
    assert 'no space' in failures[0]


@pytest.mark.asyncio
async def test_an_unexpected_error_is_reported(session, remove_vm):
    remove_vm.side_effect = KeyError('surprise')

    with _vm_states(False, False):
        failures = await session.stop_and_remove()

    assert len(failures) == 1
    assert 'surprise' in failures[0]
    assert session.is_running is False


@pytest.mark.asyncio
async def test_the_manager_passes_the_failures_on(session):
    manager = DevModeSessionManager.__new__(DevModeSessionManager)
    manager._sessions = {'s1': session}
    session.stop_and_remove = AsyncMock(return_value=['VM removal failed'])

    assert await manager.stop_and_remove_session('s1') == ['VM removal failed']
    assert manager._sessions == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(('state', 'marked_stopped'), [(False, True), (None, False)])
async def test_restore_marks_a_session_stopped_only_when_its_vm_is_known_to_be_gone(state, marked_stopped):
    manager = DevModeSessionManager.__new__(DevModeSessionManager)
    manager._sessions = {}
    db = MagicMock()
    db.get_session.return_value = MagicMock(status='running', vm_name=VM, environment_name='env')
    with (
        patch('adare.database.api.devmode.DevModeApi', return_value=db),
        patch('adare.backend.environment.database.resolve_environment_identifier', return_value='E'),
        patch('adare.backend.environment.database.get_environment_hypervisor', return_value='qemu'),
        patch('adare.backend.devmode.manager.vm_running_state', return_value=state),
    ):
        assert await manager.restore_session('s1') is None

    assert db.update_session_status.called is marked_stopped


@pytest.mark.asyncio
@pytest.mark.parametrize('stop', ['shutdown', 'stop_and_remove'])
async def test_files_the_guest_wrote_in_a_share_reach_the_host(session, remove_vm, tmp_path, stop):
    share = tmp_path / 'adare_smb_x' / 'share'
    (share / 'data').mkdir(parents=True)
    (share / 'data' / 'result.txt').write_text('guest')
    host = tmp_path / 'mine'
    note = {'data': {'host_path': str(host), 'files': {}}}
    share.with_name('staged.json').write_text(json.dumps(note))
    session.experiment_ctx.vm.config.smb_share_path = str(share)

    with _vm_states(False, False):
        await getattr(session, stop)()

    assert (host / 'result.txt').read_text() == 'guest'
    assert share.is_dir()  # goes with the VM's files: a stopped session can start again
