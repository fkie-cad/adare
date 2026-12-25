"""Guest-agent file transfer: a lost reply must never lose, repeat or truncate data silently."""

import asyncio
import base64
import shlex
import shutil
import subprocess

import pytest

from adare.hypervisor.exceptions import HypervisorException
from adare.hypervisor.qemu.qga_file_transfer import QGAFileTransfer

pytestmark = pytest.mark.unit

libvirt = pytest.importorskip('libvirt')

CONTENT = bytes(range(256)) * 800  # 200 KiB: several chunks


class GuestFiles:
    """The guest agent's file commands on a dict of files.

    ``fail(command, n)`` makes the n-th such command take effect in the guest while its reply
    gets lost, which is what a timeout looks like from the host.
    """

    def __init__(self, agent):
        self.files: dict[str, bytes] = {}
        self.open_handles: dict[int, list] = {}
        self._next_handle = 1000
        self._counts: dict[str, int] = {}
        self._lost: set[tuple[str, int]] = set()
        self.short_write_at = None
        for name in ('open', 'read', 'write', 'close'):
            agent.handlers[f'guest-file-{name}'] = self._numbered(name)

    def fail(self, command, *numbers):
        self._lost |= {(command, number) for number in numbers}

    def _numbered(self, name):
        def handle(arguments):
            self._counts[name] = number = self._counts.get(name, 0) + 1
            result = getattr(self, f'_{name}')(arguments, number)
            if (name, number) in self._lost:
                raise libvirt.libvirtError('Guest agent is not responding')
            return {'return': result}

        return handle

    def _open(self, arguments, _number):
        path, mode = arguments['path'], arguments['mode']
        if 'w' in mode:
            self.files[path] = b''
        elif path not in self.files:
            raise libvirt.libvirtError('No such file or directory')
        self._next_handle += 1
        self.open_handles[self._next_handle] = [path, 0]
        return self._next_handle

    def _write(self, arguments, number):
        data = base64.b64decode(arguments['buf-b64'])
        if number == self.short_write_at:
            data = data[:-10]
        self.files[self.open_handles[arguments['handle']][0]] += data
        return {'count': len(data), 'eof': False}

    def _read(self, arguments, _number):
        entry = self.open_handles[arguments['handle']]
        data = self.files[entry[0]][entry[1] : entry[1] + arguments['count']]
        entry[1] += len(data)
        return {'count': len(data), 'buf-b64': base64.b64encode(data).decode(), 'eof': len(data) < arguments['count']}

    def _close(self, arguments, _number):
        if self.open_handles.pop(arguments['handle'], None) is None:
            raise libvirt.libvirtError('handle was not found')
        return {}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, 'sleep', no_sleep)


@pytest.fixture
def guest(qemu_vm):
    return GuestFiles(qemu_vm.fake_agent)


@pytest.fixture
def transfer(qemu_vm):
    return QGAFileTransfer(qemu_vm)


@pytest.fixture
def host_file(tmp_path):
    path = tmp_path / 'payload.bin'
    path.write_bytes(CONTENT)
    return path


class TestUpload:
    @pytest.mark.asyncio
    async def test_plain(self, transfer, guest, host_file):
        await transfer.upload_file(host_file, '/g')
        assert guest.files['/g'] == CONTENT
        assert guest.open_handles == {}

    @pytest.mark.asyncio
    async def test_a_lost_write_reply_does_not_repeat_the_chunk(self, transfer, guest, host_file):
        guest.fail('write', 2)
        await transfer.upload_file(host_file, '/g')
        assert guest.files['/g'] == CONTENT
        assert guest.open_handles == {}

    @pytest.mark.asyncio
    async def test_a_short_write_is_noticed(self, transfer, guest, host_file):
        guest.short_write_at = 2
        await transfer.upload_file(host_file, '/g')
        assert guest.files['/g'] == CONTENT

    @pytest.mark.asyncio
    async def test_a_failing_close_is_a_failed_upload(self, transfer, guest, host_file):
        """The guest buffers writes: a full disk may only show when the file is closed."""
        guest.fail('close', *range(1, 30))
        with pytest.raises(HypervisorException, match='Failed to upload payload.bin'):
            await transfer.upload_file(host_file, '/g')

    @pytest.mark.asyncio
    async def test_gives_up_after_three_attempts(self, transfer, guest, host_file):
        guest.fail('write', *range(1, 100))
        with pytest.raises(HypervisorException, match='after 3 attempts'):
            await transfer.upload_file(host_file, '/g')

    @pytest.mark.asyncio
    async def test_a_missing_host_file(self, transfer, tmp_path):
        with pytest.raises(HypervisorException, match='Source file not found'):
            await transfer.upload_file(tmp_path / 'absent', '/g')


class TestDownload:
    @pytest.mark.asyncio
    async def test_plain(self, transfer, guest, tmp_path):
        guest.files['/g'] = CONTENT
        await transfer.download_file('/g', tmp_path / 'out' / 'f')
        assert (tmp_path / 'out' / 'f').read_bytes() == CONTENT
        assert guest.open_handles == {}

    @pytest.mark.asyncio
    async def test_a_lost_read_reply_does_not_skip_the_chunk(self, transfer, guest, tmp_path):
        guest.files['/g'] = CONTENT
        guest.fail('read', 2)
        await transfer.download_file('/g', tmp_path / 'f')
        assert (tmp_path / 'f').read_bytes() == CONTENT
        assert guest.open_handles == {}

    @pytest.mark.asyncio
    async def test_a_failed_download_leaves_no_truncated_file(self, transfer, guest, tmp_path):
        guest.files['/g'] = CONTENT
        guest.fail('read', *range(2, 100))
        with pytest.raises(HypervisorException):
            await transfer.download_file('/g', tmp_path / 'f')
        assert not (tmp_path / 'f').exists()

    @pytest.mark.asyncio
    async def test_a_missing_guest_file_is_not_retried(self, transfer, guest, qemu_vm, tmp_path):
        with pytest.raises(HypervisorException, match='No such file'):
            await transfer.download_file('/absent', tmp_path / 'f')
        assert len(qemu_vm.fake_agent.requests) == 1

    @pytest.mark.asyncio
    async def test_a_directory(self, transfer, guest, qemu_vm, tmp_path):
        guest.files |= {'/d/a': b'1', "/d/sub dir/it's": b'2'}
        qemu_vm.fake_agent.result = (0, "a\nsub dir/it's\n", '')
        await transfer.download_directory('/d', tmp_path / 'out')
        assert (tmp_path / 'out' / 'a').read_bytes() == b'1'
        assert (tmp_path / 'out' / 'sub dir' / "it's").read_bytes() == b'2'


class TestGuestCommands:
    AWKWARD = "/tmp/it's a $dir"
    AWKWARD_WINDOWS = "C:\\$Recycle.Bin\\it's"
    QUOTED_WINDOWS = "'C:\\$Recycle.Bin\\it''s'"

    @pytest.mark.asyncio
    async def test_linux_paths_are_literal(self, transfer, guest, qemu_vm, tmp_path):
        await transfer.mkdir_p(self.AWKWARD)
        await transfer.file_exists(self.AWKWARD)
        await transfer.download_directory(self.AWKWARD, tmp_path / 'out')
        await transfer.upload_directory(tmp_path, self.AWKWARD)
        for command in qemu_vm.fake_agent.executed():
            assert any(word.startswith(self.AWKWARD) for word in shlex.split(command))

    @pytest.mark.asyncio
    async def test_windows_paths_are_literal(self, windows_vm, tmp_path):
        transfer = QGAFileTransfer(windows_vm)
        await transfer.mkdir_p(self.AWKWARD_WINDOWS)
        await transfer.file_exists(self.AWKWARD_WINDOWS)
        await transfer.download_directory(self.AWKWARD_WINDOWS, tmp_path / 'out')
        for command in windows_vm.fake_agent.executed():
            assert self.QUOTED_WINDOWS in command

    @pytest.mark.asyncio
    async def test_a_failed_mkdir(self, transfer, qemu_vm):
        qemu_vm.fake_agent.result = (1, '', 'read-only')
        with pytest.raises(HypervisorException, match='read-only'):
            await transfer.mkdir_p('/x')

    @pytest.mark.parametrize(('answer', 'expected'), [('EXISTS\n', True), ('MISSING\n', False)])
    @pytest.mark.asyncio
    async def test_file_exists(self, transfer, qemu_vm, answer, expected):
        qemu_vm.fake_agent.result = (0, answer, '')
        assert await transfer.file_exists('/x') is expected


class TestUploadTar:
    @pytest.mark.asyncio
    async def test_a_failed_extraction_is_an_error(self, transfer, guest, qemu_vm, host_file):
        qemu_vm.fake_agent.result = (2, '', 'gzip: unexpected end of file')
        with pytest.raises(HypervisorException, match='unexpected end of file'):
            await transfer.upload_tar([{'source': str(host_file), 'dest': 'p'}], '/adare')

    @pytest.mark.parametrize('tar_exit_code', [0, 2])
    @pytest.mark.asyncio
    async def test_windows_reports_the_exit_code_of_tar(self, windows_vm, host_file, tar_exit_code):
        """``tar; Remove-Item`` would exit with the code of the (always fine) Remove-Item."""
        GuestFiles(windows_vm.fake_agent)
        await QGAFileTransfer(windows_vm).upload_tar([{'source': str(host_file), 'dest': 'p'}], 'C:\\adare')
        (command,) = windows_vm.fake_agent.executed()
        pwsh = shutil.which('pwsh')
        if pwsh is None:
            pytest.skip('PowerShell is not installed')
        stubs = f'function tar.exe {{ & /bin/sh -c "exit {tar_exit_code}" }}; function Remove-Item {{ }}; '
        done = subprocess.run([pwsh, '-NoProfile', '-Command', stubs + command], capture_output=True, timeout=60)
        assert done.returncode == tar_exit_code


def test_guestfish_script_quotes_its_paths(tmp_path):
    from adare.hypervisor.qemu.file_transfer.libguestfs_strategy import LibguestfsStrategy

    host = tmp_path / 'My "Project"' / 'run dir'
    script = LibguestfsStrategy._generate_retrieval_script(
        None,
        '/dev/sda4',
        [
            {'type': 'file', 'guest_path': '/adare/my file', 'host_path': host / 'f'},
            {'type': 'directory', 'guest_path': '/adare/run', 'host_path': host / 'run'},
        ],
    )
    escaped = str(host).replace('"', '\\"')
    assert script.splitlines()[2:] == [
        f'-download "/adare/my file" "{escaped}/f"',
        f'-copy-out "/adare/run" "{escaped}"',
    ]
