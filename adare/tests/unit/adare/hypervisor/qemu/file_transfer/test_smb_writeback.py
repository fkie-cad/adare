"""SMB writeback must return the guest's output without reverting host-written files.

The SMB strategy serves a *copy* of each share (setup), and copies read-write shares
back at retrieval/cleanup. The run directory is such a share, and the host keeps
writing files in it during the run (``logs/mcp_gui.log``, ``adare.log``,
``qemu_debug.log``). Copying the whole staged tree back used to reset those to their
setup-time content and mtime: every SMB run lost its cv-server log after the first
~2 s. Only files the guest created or changed may be written back.
"""

import asyncio
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from adare.hypervisor.qemu.file_transfer import smb_strategy
from adare.hypervisor.qemu.file_transfer.smb_strategy import SMBStrategy, remove_share, write_back

pytestmark = pytest.mark.unit


@pytest.fixture
def staged(tmp_path, monkeypatch):
    """An SMBStrategy after setup(), sharing ``run_dir`` read-write as tag 'run'."""
    run_dir = tmp_path / 'run'
    (run_dir / 'logs').mkdir(parents=True)
    (run_dir / 'logs' / 'mcp_gui.log').write_text('startup\n')
    (run_dir / 'logs' / 'adarevm.log').write_text('agent v1\n')

    monkeypatch.setattr(
        smb_strategy,
        'build_share_list',
        lambda ctx, is_windows, base: [
            {'tag': 'run', 'host_path': str(run_dir), 'guest_mount': '/adare/run', 'readonly': False}
        ],
    )
    monkeypatch.setattr(smb_strategy, 'build_config_json', lambda **kwargs: {})
    monkeypatch.setattr(smb_strategy, 'ensure_agent_token', lambda ctx: 'token')
    monkeypatch.setattr(smb_strategy.tempfile, 'tempdir', str(tmp_path))

    context = MagicMock()
    context.guest_platform = 'linux'
    context.experiment_run_directory.path = run_dir
    context.vm.config.vm_name = 'vm'

    strategy = SMBStrategy()
    asyncio.run(strategy.setup(context))
    return strategy, run_dir, Path(context.vm.config.smb_share_path) / 'run'


def _age(path: Path, seconds: int = 10) -> None:
    """Make a guest edit distinguishable even on filesystems with coarse mtimes."""
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + seconds * 1_000_000_000))


def test_host_log_written_after_setup_survives_writeback(staged):
    strategy, run_dir, _share = staged
    (run_dir / 'logs' / 'mcp_gui.log').write_text('startup\nStarting text search for: ...\n')
    (run_dir / 'logs' / 'adare.log').write_text('host log\n')

    write_back(strategy._smb_dir)

    assert (run_dir / 'logs' / 'mcp_gui.log').read_text() == 'startup\nStarting text search for: ...\n'
    assert (run_dir / 'logs' / 'adare.log').read_text() == 'host log\n'


def test_guest_written_files_are_copied_back(staged):
    strategy, run_dir, share = staged
    (share / 'artifacts').mkdir()
    (share / 'artifacts' / 'evidence.bin').write_bytes(b'\x00guest')
    (share / 'logs' / 'adarevm.log').write_text('agent v1\nagent finished\n')
    _age(share / 'logs' / 'adarevm.log')
    (share / 'empty_dir').mkdir()

    write_back(strategy._smb_dir)

    assert (run_dir / 'artifacts' / 'evidence.bin').read_bytes() == b'\x00guest'
    assert (run_dir / 'logs' / 'adarevm.log').read_text() == 'agent v1\nagent finished\n'
    assert (run_dir / 'empty_dir').is_dir()


def test_writeback_is_idempotent_and_cleanup_removes_the_share(staged):
    strategy, run_dir, share = staged
    (share / 'late.txt').write_text('guest')
    write_back(strategy._smb_dir)
    (run_dir / 'late.txt').write_text('host changed it afterwards')

    strategy.cleanup()  # it is not copied again

    assert (run_dir / 'late.txt').read_text() == 'host changed it afterwards'
    assert not share.exists()
    assert list(share.parents[2].glob('adare_smb_*')) == []


def test_another_process_copies_back_and_again_what_is_new_since(staged):
    """``adare dev stop`` and ``dev remove`` know the share only by the path in the VM's config."""
    _strategy, run_dir, share = staged
    (share / 'first.txt').write_text('1')
    write_back(str(share.parent))
    (run_dir / 'first.txt').unlink()
    (share / 'second.txt').write_text('2')
    write_back(str(share.parent))
    assert not (run_dir / 'first.txt').exists()
    assert (run_dir / 'second.txt').read_text() == '2'
    assert remove_share(str(share.parent)) == share.parents[1]
    write_back(str(share.parent))  # gone: nothing to do


def test_only_folders_of_shares_are_removed(tmp_path):
    (tmp_path / 'mine' / 'share').mkdir(parents=True)
    old = tmp_path / 'adare_smb_vm_x'  # before the share had its own folder
    old.mkdir()
    assert remove_share(None) is None
    assert remove_share(tmp_path / 'mine' / 'share') is None
    assert remove_share(old) == old and not old.exists()
    assert (tmp_path / 'mine').is_dir()


def test_a_second_boot_replaces_the_share_of_the_first(staged):
    strategy, run_dir, share = staged
    (share / 'from_first_boot.txt').write_text('guest')
    context = MagicMock()
    context.guest_platform = 'linux'
    context.experiment_run_directory.path = run_dir
    context.vm.config.vm_name = 'vm'
    asyncio.run(strategy.setup(context))
    assert not share.exists()
    assert (Path(context.vm.config.smb_share_path) / 'run' / 'from_first_boot.txt').read_text() == 'guest'
