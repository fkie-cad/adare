"""Host-side backend: Windows guests are read from the image (files, registry), without the agent."""

import asyncio
import posixpath
import struct
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace

import pytest

import adare.backend.hostside.windows_guest as windows_guest
from adare.backend.hostside.commands import CLASS_GUEST, WindowsCommandPlanner
from adare.backend.hostside.disk import DiskError
from adare.backend.hostside.fsdiff import diff
from adare.backend.hostside.guestfs import GuestFileNotFound, GuestFSError, GuestFSUnsupported
from adare.backend.hostside.registry_hive import BINS, ENTRY_HEADER, NO_CELL, Hive, HiveError, marvin32, replay
from adare.exceptions import LoggedException

pytestmark = pytest.mark.unit

CONFIG = '/Windows/System32/config'
SID = 'S-1-5-21-1-2-3-1001'


# -- hives and a volume to test with ------------------------------------------------------


class HiveBuilder:
    def __init__(self, tree: dict):
        """``tree``: key name -> subtree (dict) or, for a value, (type, data)."""
        self.bins = bytearray(b'hbin' + bytes(28))
        self.root = self._key('ROOT', tree)
        self.bins += bytes(-len(self.bins) % 4096)

    def _cell(self, body: bytes) -> int:
        size = (len(body) + 4 + 7) & ~7
        at = len(self.bins)
        self.bins += struct.pack('<i', -size) + body.ljust(size - 4, b'\0')
        return at

    def _list(self, cells: list[int]) -> int:
        return self._cell(struct.pack(f'<{len(cells)}I', *cells)) if cells else NO_CELL

    def _value(self, name: str, kind: int, data: bytes) -> int:
        size = len(data)
        if size <= 4:
            size, at = size | 0x80000000, struct.unpack('<I', data.ljust(4, b'\0'))[0]
        elif size > 16344:
            parts = [self._cell(data[i : i + 16344]) for i in range(0, size, 16344)]
            at = self._cell(b'db' + struct.pack('<HI', len(parts), self._list(parts)))
        else:
            at = self._cell(data)
        raw = name.encode('latin-1')
        return self._cell(b'vk' + struct.pack('<HIIIHH', len(raw), size, at, kind, 1, 0) + raw)

    def _key(self, name: str, tree: dict) -> int:
        keys = [self._key(n, t) for n, t in tree.items() if isinstance(t, dict)]
        values = [self._value(n, *v) for n, v in tree.items() if not isinstance(v, dict)]
        listing = b'lh' + struct.pack('<H', len(keys)) + b''.join(struct.pack('<II', k, 0) for k in keys)
        body = bytearray(76)
        body[:2] = b'nk'
        struct.pack_into('<H', body, 2, 0x20)
        struct.pack_into('<I', body, 0x14, len(keys))
        struct.pack_into('<I', body, 0x1C, self._cell(listing) if keys else NO_CELL)
        struct.pack_into('<II', body, 0x24, len(values), self._list(values))
        raw = name.encode('latin-1')
        struct.pack_into('<H', body, 0x48, len(raw))
        return self._cell(bytes(body) + raw)

    def file(self, first: int = 1, second: int = 1) -> bytes:
        head = bytearray(BINS)
        head[:4] = b'regf'
        struct.pack_into('<II', head, 4, first, second)
        struct.pack_into('<II', head, 0x14, 1, 5)
        struct.pack_into('<II', head, 0x24, self.root, len(self.bins))
        return bytes(head + self.bins)


def sz(text: str) -> tuple[int, bytes]:
    return 1, (text + '\0').encode('utf-16-le')


def dword(number: int) -> tuple[int, bytes]:
    return 4, struct.pack('<I', number)


def log_file(*entries: tuple[int, bytes]) -> bytes:
    """A log whose entries (sequence number, new bins) each rewrite the whole hive."""
    log = b'regf'.ljust(512, b'\0')
    for sequence, bins in entries:
        body = struct.pack('<II', 0, len(bins)) + bins
        size = (ENTRY_HEADER + len(body) + 511) & ~511
        body = body.ljust(size - ENTRY_HEADER, b'\0')
        head = b'HvLE' + struct.pack('<IIIII', size, 0, sequence, len(bins), 1) + struct.pack('<Q', marvin32(body))
        log += head + struct.pack('<Q', marvin32(head)) + body
    return log


class FakeVolume:
    """The part of ``adare_ntfs.Volume`` that ``WindowsGuestFS`` uses, on a dict of files."""

    def __init__(self, files: dict[str, bytes], streams: dict[str, bytes] | None = None, read_only: tuple = ()):
        self.files, self.streams, self.read_only, self.closed = files, streams or {}, read_only, False
        self.folders = {'/'}
        for path in files:
            while (path := posixpath.dirname(path)) != '/':
                self.folders.add(path)
        self.numbers = {p.lower(): 100 + i for i, p in enumerate([*sorted(self.folders), *files])}
        self.names = {p.lower(): p for p in [*self.folders, *files]}

    def _real(self, path: str) -> str:
        if path.lower() not in self.names:
            raise FileNotFoundError(path)
        return self.names[path.lower()]

    def stat(self, path: str, follow: bool = True) -> SimpleNamespace:
        real = self._real(path)
        return SimpleNamespace(
            path=real,
            record=self.numbers[real.lower()],
            is_dir=real in self.folders,
            size=len(self.files.get(real, b'')),
            attributes=1 if real in self.read_only else 0,
            created=100.0,
            modified=200.0,
            changed=300.0,
            accessed=400.0,
            link_target=None,
            streams=[(k.split(':')[1], len(v)) for k, v in self.streams.items() if k.split(':')[0] == real],
        )

    def listdir(self, path: str) -> list[str]:
        real = self._real(path)
        if real not in self.folders:
            raise NotADirectoryError(path)
        every = [p for p in self.names.values() if p != '/']
        return [posixpath.basename(p) for p in every if posixpath.dirname(p) == real]

    def read(self, path: str, stream: str = '') -> bytes:
        real = self._real(path)
        return self.streams[f'{real}:{stream}'] if stream else self.files[real]

    def extract(self, path: str, dest) -> int:
        return dest.write_bytes(self.read(path))

    def walk(self) -> list[SimpleNamespace]:
        own = SimpleNamespace(**{**self.stat('/').__dict__, 'path': '/$MFT', 'record': 0})
        lost = SimpleNamespace(**{**self.stat('/').__dict__, 'path': '/$Orphan/900'})
        return [own, lost, *(self.stat(p) for p in self.names.values())]

    def close(self) -> None:
        self.closed = True


def hives(version: str = '1') -> dict[str, bytes]:
    system = {
        'Select': {'Current': dword(1)},
        'ControlSet001': {
            'Control': {'TimeZoneInformation': {'ActiveTimeBias': dword((-120) & 0xFFFFFFFF)}},
            'Hardware Profiles': {'0001': {'Software': {'Dpi': dword(96)}}},
        },
    }
    software = {
        'Classes': {'.txt': {'': sz('txtfile')}, '.own': {'': sz('machine')}},
        'Acme': {'Version': sz(version), 'Big': (3, bytes(range(256)) * 200)},
        'Microsoft': {
            'Windows NT': {
                'CurrentVersion': {
                    'ProductName': sz('Windows 10 Pro'),
                    'CurrentBuild': sz('26200'),
                    'UBR': dword(8037),
                    'DisplayVersion': sz('25H2'),
                    'ProfileList': {SID: {'ProfileImagePath': (2, sz(r'%SystemDrive%\Users\adare')[1])}},
                }
            }
        },
    }
    user = {'Software': {'Acme': {'Recent': (7, 'a\0b\0\0'.encode('utf-16-le')), 'Seen': (11, bytes([5] + [0] * 7))}}}
    return {
        f'{CONFIG}/SYSTEM': HiveBuilder(system).file(),
        f'{CONFIG}/SOFTWARE': HiveBuilder(software).file(),
        '/Users/adare/NTUSER.DAT': HiveBuilder(user).file(),
        '/Users/adare/AppData/Local/Microsoft/Windows/UsrClass.dat': HiveBuilder({'.own': {'': sz('user')}}).file(),
    }


def open_fs(monkeypatch, files=None, user='adare', **kw) -> windows_guest.WindowsGuestFS:
    volume = FakeVolume({**hives(), '/Users/adare/Desktop/Note.txt': b'hello', **(files or {})}, **kw)
    other = FakeVolume({'/recovery.bin': b''})
    monkeypatch.setattr(windows_guest, '_open_volumes', lambda image: ([other, volume], None))
    fs = windows_guest.WindowsGuestFS('disk.qcow2', user=user)
    assert other.closed and not volume.closed
    return fs


# -- hive files --------------------------------------------------------------------------


def test_marvin32_known_answer():
    # vectors of the .NET runtime's Marvin tests
    assert marvin32(b'', 0x004FB61A001BDBCC) == 0x30ED35C100CD3C7D
    assert marvin32(b'\xaf', 0x004FB61A001BDBCC) == 0x48E73FC77D75DDC1


def test_values_have_their_types():
    hive = Hive(hives()[f'{CONFIG}/SOFTWARE'])
    acme = hive.find('ACME')
    assert acme is not None
    big = hive.value(acme, 'big')
    assert big is not None and big.type_name == 'REG_BINARY'
    assert big.typed == bytes(range(256)) * 200  # above 16344 bytes the data is split
    assert hive.value(acme, 'nope') is None
    assert hive.find(r'Acme\Nope') is None


def test_an_unwritten_change_is_taken_from_the_logs():
    old, new, newer = (HiveBuilder({'Acme': {'Version': sz(v)}}) for v in '123')
    data, applied = replay(
        old.file(first=7, second=5), [log_file((6, bytes(newer.bins))), log_file((5, bytes(new.bins)))]
    )
    assert applied == 2
    hive = Hive(data)
    assert hive.value(hive.find('Acme'), 'Version').typed == '3'


def test_a_torn_or_older_log_entry_is_not_used():
    old, new = (HiveBuilder({'Acme': {'Version': sz(v)}}) for v in '12')
    torn = bytearray(log_file((5, bytes(new.bins))))
    torn[700] ^= 1
    assert replay(old.file(7, 5), [bytes(torn)])[1] == 0
    assert replay(old.file(7, 5), [log_file((4, bytes(new.bins)))])[1] == 0
    assert replay(old.file(5, 5), [log_file((5, bytes(new.bins)))])[1] == 0  # the hive is up to date


def test_a_damaged_hive_is_an_error():
    with pytest.raises(HiveError):
        Hive(b'no hive')
    data = bytearray(hives()[f'{CONFIG}/SOFTWARE'])
    data[0x24:0x28] = b'\xf0\xff\xff\x7f'  # the root key is outside the file
    with pytest.raises(HiveError):
        Hive(data).find('Acme')


# -- registry paths ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ('key', 'name', 'typed'),
    [
        (r'HKLM\Software\Acme', 'version', '1'),
        (r'HKEY_LOCAL_MACHINE\SYSTEM\CurrentControlSet\Control\TimeZoneInformation', 'ActiveTimeBias', 2**32 - 120),
        (r'HKCU\Software\Acme', 'Recent', ['a', 'b']),
        (rf'HKU\{SID}\Software\Acme', 'Seen', 5),
        (r'HKCR\.txt', '', 'txtfile'),
        (r'HKCR\.own', '', 'user'),  # the user's own entry comes first
        (r'HKCU\Software\Classes\.own', '', 'user'),
        (rf'HKU\{SID}_Classes\.own', '', 'user'),
        (r'HKCC\Software', 'Dpi', 96),
    ],
)
def test_registry_names_lead_to_the_right_hive(monkeypatch, key, name, typed):
    registry = open_fs(monkeypatch).registry
    assert registry.key_exists(key)
    assert registry.value(key, name).typed == typed


def test_registry_answers_no_or_says_why_not(monkeypatch):
    registry = open_fs(monkeypatch).registry
    assert not registry.key_exists(r'HKLM\SOFTWARE\Nope')
    assert not registry.key_exists(r'HKU\S-1-5-21-9\Software')
    with pytest.raises(GuestFSUnsupported, match='while Windows runs'):
        registry.key_exists(r'HKLM\HARDWARE\DESCRIPTION')
    with pytest.raises(ValueError, match='invalid registry path'):
        registry.key_exists(r'NOPE\x')
    with pytest.raises(GuestFSUnsupported, match='name of the VM user'):
        open_fs(monkeypatch, user=None).registry.key_exists(r'HKCU\Software')


# -- files -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    'path', [r'C:\Users\adare\Desktop\note.txt', 'c:/users/ADARE/desktop/NOTE.TXT', '/Users/adare/Desktop/Note.txt']
)
def test_paths_as_windows_understands_them(monkeypatch, tmp_path, path):
    fs = open_fs(monkeypatch)
    assert fs.read_bytes(path) == b'hello'
    assert fs.stat(path).size == 5
    assert fs.extract(path, tmp_path / 'x' / 'copy').read_bytes() == b'hello'


def test_missing_files_and_other_drives(monkeypatch):
    fs = open_fs(monkeypatch)
    with pytest.raises(GuestFileNotFound):
        fs.stat(r'C:\nope')
    assert not fs.exists(r'C:\nope')
    with pytest.raises(GuestFSUnsupported, match='only drive C:'):
        fs.stat(r'D:\x')


def test_streams(monkeypatch):
    fs = open_fs(monkeypatch, streams={'/Users/adare/Desktop/Note.txt:Zone.Identifier': b'[ZoneTransfer]'})
    path = r'C:\Users\adare\Desktop\Note.txt:Zone.Identifier'
    assert fs.read_bytes(path) == b'[ZoneTransfer]'
    assert fs.stat(path).size == 14
    with pytest.raises(GuestFileNotFound):
        fs.stat(r'C:\Users\adare\Desktop\Note.txt:nope')


def test_glob_ignores_case(monkeypatch):
    found = open_fs(monkeypatch).glob(r'C:\Users\*\Desktop\*.TXT')
    assert found == ['C:/Users/adare/Desktop/Note.txt']


def test_diff_leaves_out_what_is_no_user_file(monkeypatch):
    before = open_fs(monkeypatch, files={'/pagefile.sys': b'1'})
    after = open_fs(monkeypatch, files={'/pagefile.sys': b'12', '/Users/adare/new.txt': b'x'})
    result = diff(before, after)
    assert 'C:/Users/adare/new.txt' in str(result)
    assert not any(word in str(result) for word in ('pagefile', '$MFT', '$Orphan'))


def test_image_without_windows(monkeypatch):
    volume = FakeVolume({'/x': b''})
    monkeypatch.setattr(windows_guest, '_open_volumes', lambda image: ([volume], None))
    with pytest.raises(DiskError, match='no volume with a Windows installation'):
        windows_guest.WindowsGuestFS('disk.qcow2')
    assert volume.closed


def test_the_missing_module_is_named(monkeypatch, tmp_path):
    monkeypatch.setitem(__import__('sys').modules, 'adare_ntfs', None)
    with pytest.raises(DiskError, match=r'uv pip install \./adare-ntfs'):
        windows_guest.WindowsGuestFS(tmp_path / 'disk.qcow2')


def test_what_the_guest_says_about_itself(monkeypatch):
    fs = open_fs(monkeypatch)
    assert fs.tzinfo().utcoffset(None) == timedelta(hours=2)
    assert fs.os_info() == {
        'name': 'Windows 11 Pro',
        'version_id': '25H2',
        'version': '10.0.26200.8037',
        'source': 'offline image (registry)',
    }


# -- tests and commands of a playbook ------------------------------------------------------


def test_the_command_proxy_of_a_windows_image(monkeypatch):
    from adare.backend.hostside.testing import GuestFSCommandProxy

    fs = open_fs(monkeypatch, read_only=('/Users/adare/Desktop/Note.txt',))
    proxy = GuestFSCommandProxy(fs, fs.tzinfo())
    assert proxy.is_windows
    assert asyncio.run(proxy.registry_key_exists(r'HKLM\SOFTWARE\Acme'))
    assert asyncio.run(proxy.registry_value_get(r'HKLM\SOFTWARE\Acme', 'Version')) == (True, '1', 'REG_SZ')
    assert asyncio.run(proxy.registry_value_get(r'HKLM\SOFTWARE\Acme', 'No')) == (False, None, None)
    assert asyncio.run(proxy.get_file_permissions(r'C:\Users\adare\Desktop\Note.txt')) == {'permissions': '444'}
    times = asyncio.run(proxy.get_file_timestamps(r'C:\Users\adare\Desktop\Note.txt'))
    assert times == {'mtime': 200.0, 'atime': 400.0, 'ctime': 100.0}


@pytest.mark.parametrize('command', ['reg add HKCU\\X', 'echo a > C:\\x.txt', 'touch /tmp/x'])
def test_commands_are_refused_before_boot(command):
    plan = WindowsCommandPlanner().plan(command, admin=True)
    assert plan.category == CLASS_GUEST and not plan.stageable
    assert 'Windows guest' in plan.reason


def test_read_errors_name_the_file(monkeypatch):
    fs = open_fs(monkeypatch)
    monkeypatch.setattr(fs._volume, 'read', lambda *a: (_ for _ in ()).throw(RuntimeError('unsupported: lzx')))
    with pytest.raises(GuestFSError, match=r'Note\.txt: unsupported: lzx'):
        fs.read_bytes('C:/Users/adare/Desktop/Note.txt')


# -- start of the VM -----------------------------------------------------------------------


class _Watch:
    """A screen that is dark until ``lit`` says otherwise; time passes only when somebody sleeps."""

    now = 0.0
    lit = staticmethod(lambda: True)

    def __init__(self, vm):
        self.since = None

    async def sample(self):
        self.since = (self.since if self.since is not None else self.now) if self.lit() else None

    def settled_for(self):
        return self.now - self.since if self.since is not None else 0.0

    def content_share(self):
        return 1.0 if self.lit() else 0.001


def _boot(tmp_path, monkeypatch, platform, lit):
    """Boot a session; return the moments at which the VM was stopped and started again."""
    import adare.backend.hostside.session as module

    resets, calls = [], []

    async def start(**kw):
        calls.append('start')

    async def stop(force=False, silent=False):
        assert force  # a crashed guest does not answer
        calls.append('stop')
        resets.append(_Watch.now)

    async def sleep(seconds):
        _Watch.now += seconds

    _Watch.now = 0.0
    monkeypatch.setattr(_Watch, 'lit', staticmethod(lambda: lit(resets)))
    monkeypatch.setattr('adare.hypervisor.qemu.boot_watch.BootScreenWatch', _Watch)
    monkeypatch.setattr('adare.backend.experiment.stagectxmanager.StageCtxManager', lambda *a: nullcontext())
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: _Watch.now, time=lambda: _Watch.now))
    monkeypatch.setattr(module, 'asyncio', SimpleNamespace(sleep=sleep))
    context = SimpleNamespace(
        guest_platform=platform,
        experiment_run_ulid='run',
        user_interrupt_event=None,
        timestamp_before_vm_start=None,
        vm=SimpleNamespace(start=start, stop=stop),
        experiment_run_directory=SimpleNamespace(path=tmp_path, log_directory=tmp_path / 'logs'),
    )
    session = module.HostsideSession(context)
    session.vm = context.vm
    asyncio.run(session.boot())
    assert calls == ['start', *['stop', 'start'] * len(resets)]
    return resets


def test_windows_that_stays_dark_is_started_again(tmp_path, monkeypatch):
    resets = _boot(tmp_path, monkeypatch, 'windows', lit=lambda resets: bool(resets))
    assert len(resets) == 1 and 40 < resets[0] < 50


def test_a_dark_screen_does_not_restart_forever(tmp_path, monkeypatch):
    with pytest.raises(LoggedException, match='did not settle'):
        _boot(tmp_path, monkeypatch, 'windows', lit=lambda resets: False)
    assert _Watch.now > 400


def test_linux_and_healthy_windows_are_left_alone(tmp_path, monkeypatch):
    assert _boot(tmp_path, monkeypatch, 'windows', lit=lambda resets: _Watch.now > 30) == []
    assert _boot(tmp_path, monkeypatch, 'linux', lit=lambda resets: _Watch.now > 200) == []
