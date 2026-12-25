"""``adare vm prune``: which disk files it calls orphaned, and that a preview deletes nothing."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from adare.cli import vm as vm_cli
from adare.config import configdirectory

pytestmark = pytest.mark.unit

KEPT = [
    'vms/used-base.qcow2',
    'vms/used-nvram.fd',
    'vms/instance_run_1-nvram.fd',
    'vms/gone-overlay-1-base.qcow2',
    'vms/gone-dev-1-base.qcow2',
    'vms/gone-dev-1-nvram.fd',
    'vms/gone.qcow2',
    'recipe-bases/win-recipebase-aaaaaaaaaaaa.qcow2',
    'recipe-bases/win-recipebase-bbbbbbbbbbbb.partial-4242-9f.qcow2',
    'recipe-bases/win-recipebase-bbbbbbbbbbbb.lock',
]
#: In the order they are listed.
ORPHANS = [
    'vms/gone-base.qcow2',
    'vms/gone-nvram.fd',
    'vms/alone-nvram.fd',
    'recipe-bases/win-recipebase-bbbbbbbbbbbb.qcow2',
]


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    for name in (*KEPT, *ORPHANS):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b'x' * 4096)
    api = MagicMock()
    api.__enter__.return_value = api
    api.get_all_vms.return_value = [SimpleNamespace(name='used')]
    api.get_all_vm_instances.return_value = [SimpleNamespace(instance_name='instance_run_1')]
    monkeypatch.setattr(configdirectory, 'RECIPE_BASE_CACHE_DIR', tmp_path / 'recipe-bases')
    monkeypatch.setattr(vm_cli, '_live_recipe_base_hashes', lambda: {'aaaaaaaaaaaa'})
    for name in ('_expire_dev_sessions', '_print_reconcile_report', '_print_unreferenced_vms'):
        monkeypatch.setattr(vm_cli, name, MagicMock())
    monkeypatch.setattr(vm_cli, '_print_stopped_dev_sessions', MagicMock())
    with (
        patch('adare.hypervisor.qemu.mixins.configuration.get_qemu_disk_dir', return_value=tmp_path / 'vms'),
        patch('adare.hypervisor.qemu.mixins.configuration.find_stale_sockets', return_value=[]) as sockets,
        patch('adare.backend.vm.run_instances.reconcile_instances', new=MagicMock()),
        patch('adare.backend.vm.database.run_blocking'),
        patch('adare.database.api.vm.VmApi', return_value=api),
    ):
        yield SimpleNamespace(root=tmp_path, sockets=sockets)


def _files(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob('*') if path.is_file()}


def _prune(dry_run, sockets=False):
    vm_cli.exec_vm_prune(SimpleNamespace(dry_run=dry_run, sockets=sockets))


def test_a_preview_lists_the_orphans_and_deletes_nothing(workspace, capsys):
    _prune(dry_run=True)

    out = capsys.readouterr().out
    listed = [line.split()[-1] for line in out.splitlines() if line.endswith(('.qcow2', '.fd'))]
    assert listed == [Path(name).name for name in ORPHANS]
    assert 'nothing deleted' in out
    assert _files(workspace.root) == {*KEPT, *ORPHANS}


def test_force_deletes_exactly_the_orphans(workspace, capsys):
    _prune(dry_run=False)

    assert _files(workspace.root) == set(KEPT)
    assert '4 file(s)' in capsys.readouterr().out


def test_nothing_to_reclaim(workspace, capsys):
    for name in ORPHANS:
        (workspace.root / name).unlink()

    _prune(dry_run=False)

    assert 'nothing to reclaim' in capsys.readouterr().out
    assert _files(workspace.root) == set(KEPT)


def test_dead_sockets_only_go_when_asked_for(workspace):
    socket = workspace.root / 'dead.qmp'
    socket.touch()
    workspace.sockets.return_value = [socket]

    _prune(dry_run=False)
    assert socket.exists()

    _prune(dry_run=True, sockets=True)
    assert socket.exists()

    _prune(dry_run=False, sockets=True)
    assert not socket.exists()


def test_a_file_that_cannot_be_deleted_does_not_stop_the_others(workspace, capsys):
    unlink = Path.unlink

    def refuse(path, *args, **kwargs):
        if path.name == 'gone-base.qcow2':
            raise PermissionError('busy')
        unlink(path, *args, **kwargs)

    with patch.object(Path, 'unlink', refuse):
        _prune(dry_run=False)

    assert _files(workspace.root) == {*KEPT, 'vms/gone-base.qcow2'}
    assert '3 file(s)' in capsys.readouterr().out
