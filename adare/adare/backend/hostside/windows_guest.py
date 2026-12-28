"""A stopped Windows guest read from its disk image: files (NTFS) and the registry.

:class:`WindowsGuestFS` is the :class:`~adare.backend.hostside.guestfs.GuestFS` of a Windows image.
``qemu-nbd`` serves the image (it knows qcow2 and backing files), the ``adare_ntfs`` module reads the
file system. Guest paths may be written ``C:\\Users\\x`` or ``C:/Users/x``; answers use ``C:/Users/x``.
Names are not case-sensitive, junctions and symbolic links are followed, ``file.txt:stream`` names a
stream.
"""

from __future__ import annotations

import contextlib
import fnmatch
import importlib
import io
import logging
import posixpath
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, timedelta, timezone, tzinfo
from pathlib import Path
from types import ModuleType
from typing import Any, BinaryIO

from adare.backend.hostside.disk import QCOW2_MAGIC, DiskError
from adare.backend.hostside.guestfs import (
    S_IFDIR,
    S_IFLNK,
    S_IFREG,
    GuestFileNotFound,
    GuestFS,
    GuestFSError,
    GuestFSUnsupported,
    GuestStat,
)
from adare.backend.hostside.registry_hive import Hive, HiveError, Key, Value, replay

log = logging.getLogger(__name__)

DRIVE = 'C:'
CONFIG = f'{DRIVE}/Windows/System32/config'
READ_ONLY = 0x1
FIRST_USER_RECORD = 24  # the file table starts with the file system's own files
SERVER_START_SECONDS = 20.0
WINDOWS_11_BUILD = 22000


def _ntfs_module() -> ModuleType:
    try:
        return importlib.import_module('adare_ntfs')
    except ImportError as e:
        raise DiskError(
            'reading a Windows guest from the host needs the adare-ntfs package: run '
            "'uv pip install ./adare-ntfs' in the ADARE checkout (it needs a Rust toolchain)"
        ) from e


def _open_volumes(image: Path) -> tuple[list[Any], subprocess.Popen | None]:
    """The NTFS volumes of ``image`` and the ``qemu-nbd`` behind them, which ends with the last open volume."""
    module = _ntfs_module()
    if not image.is_file():
        raise DiskError(f'{image} does not exist')
    with image.open('rb') as fh:
        if fh.read(4) != QCOW2_MAGIC:
            return list(module.open_raw(image)), None
    program = shutil.which('qemu-nbd')
    if program is None:
        raise DiskError('qemu-nbd is not installed (it belongs to QEMU; on Debian/Ubuntu: qemu-utils)')
    with tempfile.TemporaryDirectory(prefix='adare_nbd_') as folder, tempfile.TemporaryFile() as output:
        socket = f'{folder}/s'
        server = subprocess.Popen(
            [program, '--read-only', '--shared=8', '--format=qcow2', '--export-name=disk', f'--socket={socket}', image],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
        )
        deadline = time.monotonic() + SERVER_START_SECONDS
        while not Path(socket).exists() and server.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        try:
            return list(module.open_nbd(socket, 'disk')), server
        except (OSError, module.NtfsError) as e:
            server.terminate()
            server.wait()
            output.seek(0)
            said = output.read().decode(errors='replace').strip()
            raise DiskError(f'cannot read the Windows disk {image}: {said or e}') from e


class WindowsGuestFS(GuestFS):
    """Drive ``C:`` of a quiesced Windows image."""

    consistency = 'quiesced-image'
    is_windows = True
    diff_excludes = (f'{DRIVE}/pagefile.sys', f'{DRIVE}/swapfile.sys', f'{DRIVE}/hiberfil.sys')

    def __init__(self, image: str | Path, user: str | None = None):
        self.origin = str(image)
        volumes, self._server = _open_volumes(Path(image))
        self._volume: Any = next((v for v in volumes if self._has_windows(v)), None)
        for volume in volumes:
            if volume is not self._volume:
                volume.close()
        if self._volume is None:
            raise DiskError(f'{image}: no volume with a Windows installation found (BitLocker is not supported)')
        self.registry = WindowsRegistry(self, user)

    @staticmethod
    def _has_windows(volume: Any) -> bool:
        with contextlib.suppress(OSError, RuntimeError):
            return not volume.stat('/Windows/System32/config/SYSTEM').is_dir
        return False

    # -- paths -------------------------------------------------------------------------------

    @staticmethod
    def _in_volume(path: str) -> str:
        r"""``C:\Users\x`` -> ``/Users/x``."""
        text = path.replace('\\', '/').lstrip('/')
        if match := re.match(r'([A-Za-z]):(?=/|$)', text):
            if match[1].upper() != DRIVE[0]:
                raise GuestFSUnsupported(f'{path}: only drive {DRIVE} is read from the image')
            text = text[2:]
        return posixpath.normpath('/' + text.lstrip('/'))

    @classmethod
    def _shown(cls, volume_path: str) -> str:
        return DRIVE + volume_path

    @staticmethod
    def _split_stream(volume_path: str) -> tuple[str, str]:
        folder, name = posixpath.split(volume_path)
        name, _, stream = name.partition(':')
        return posixpath.join(folder, name), stream

    def mirror_name(self, path: str) -> str:
        return DRIVE[0] + self._in_volume(path)

    @contextlib.contextmanager
    def _errors(self, path: str) -> Iterator[None]:
        try:
            yield
        except FileNotFoundError as e:
            raise GuestFileNotFound(path) from e
        except (OSError, RuntimeError) as e:
            if isinstance(e, GuestFSError):
                raise
            raise GuestFSError(f'{path}: {e}') from e

    # -- GuestFS -----------------------------------------------------------------------------

    def _stat_of(self, entry: Any, path: str) -> GuestStat:
        if entry.link_target is not None:
            mode = S_IFLNK | 0o777
        elif entry.is_dir:
            mode = S_IFDIR | 0o777
        else:  # the mode bits Python reports on Windows
            mode = S_IFREG | (0o444 if entry.attributes & READ_ONLY else 0o666)
            if path.lower().endswith(('.exe', '.bat', '.cmd', '.com')):
                mode |= 0o111
        return GuestStat(
            path=path,
            size=entry.size,
            mode=mode,
            uid=0,
            gid=0,
            atime=entry.accessed,
            mtime=entry.modified,
            ctime=entry.changed,
            crtime=entry.created,
            inode=entry.record,
            link_target=entry.link_target,
        )

    def stat(self, path: str, follow: bool = True) -> GuestStat:
        inside = self._in_volume(path)
        file, stream = self._split_stream(inside)
        with self._errors(path):
            entry = self._volume.stat(file, follow)
        found = self._stat_of(entry, self._shown(inside))
        if stream:
            sizes = {name.lower(): size for name, size in entry.streams}
            if stream.lower() not in sizes:
                raise GuestFileNotFound(path)
            return GuestStat(**{**found.__dict__, 'size': sizes[stream.lower()], 'mode': S_IFREG | 0o666})
        return found

    def listdir(self, path: str) -> list[str]:
        with self._errors(path):
            return list(self._volume.listdir(self._in_volume(path)))

    def open(self, path: str) -> BinaryIO:
        file, stream = self._split_stream(self._in_volume(path))
        with self._errors(path):
            return io.BytesIO(self._volume.read(file, stream))

    def extract(self, path: str, dest: Path) -> Path:
        dest = Path(dest)
        if self._split_stream(self._in_volume(path))[1] or self.stat(path).is_dir:
            return super().extract(path, dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._errors(path):
                self._volume.extract(self._in_volume(path), dest)
        except GuestFSError:
            dest.unlink(missing_ok=True)  # never leave the part that could be read
            raise
        return dest

    def iter_tree(self, top: str = '/') -> Iterator[GuestStat]:
        """Every file and directory below ``top``, straight from the file table (no order)."""
        above = self._in_volume(top).rstrip('/').lower() + '/'
        with self._errors(top):
            entries = self._volume.walk()
        for entry in entries:
            own = entry.record < FIRST_USER_RECORD or entry.path.startswith(('/$Orphan/', '/$Extend/'))
            if not own and entry.path.lower().startswith(above):
                yield self._stat_of(entry, self._shown(entry.path))

    def glob(self, pattern: str) -> list[str]:
        matches = ['/']
        for part in filter(None, self._in_volume(pattern).split('/')):
            if any(c in part for c in '*?['):
                found = []
                for base in matches:
                    names = self.listdir(base) if self.is_dir(base) else []
                    hits = fnmatch.filter([n.lower() for n in names], part.lower())
                    found += [posixpath.join(base, n) for n in names if n.lower() in hits]
                matches = found
            else:
                matches = [p for p in (posixpath.join(base, part) for base in matches) if self.lexists(p)]
        return [self._shown(p) for p in matches]

    def close(self) -> None:
        self._volume.close()
        if self._server is not None:
            try:
                self._server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._server.terminate()
                self._server.wait()

    # -- what the guest says about itself ----------------------------------------------------

    def tzinfo(self) -> tzinfo:
        """The guest's offset from UTC when it was last running."""
        key = r'HKLM\SYSTEM\CurrentControlSet\Control\TimeZoneInformation'
        value = self.registry.value(key, 'ActiveTimeBias')
        if value is None or len(value.data) != 4:
            return UTC
        minutes = int.from_bytes(value.data, 'little', signed=True)
        return timezone(-timedelta(minutes=minutes))

    def os_info(self) -> dict[str, Any]:
        key = r'HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion'

        def read(name: str) -> Any:
            value = self.registry.value(key, name)
            return value.typed if value else None

        name, build = read('ProductName'), read('CurrentBuild')
        if name and str(build).isdigit() and int(build) >= WINDOWS_11_BUILD:
            name = name.replace('Windows 10', 'Windows 11')  # Windows 11 still calls itself 10 here
        return {
            'name': name,
            'version_id': read('DisplayVersion'),
            'version': f'10.0.{build}.{read("UBR")}',
            'source': 'offline image (registry)',
        }


class WindowsRegistry:
    """Keys and values by the names programs use (``HKLM\\...``, ``HKCU\\...``), from the hive files."""

    ROOTS = {
        'HKEY_LOCAL_MACHINE': 'HKLM',
        'HKEY_CURRENT_USER': 'HKCU',
        'HKEY_USERS': 'HKU',
        'HKEY_CLASSES_ROOT': 'HKCR',
        'HKEY_CURRENT_CONFIG': 'HKCC',
    }
    MACHINE_HIVES = ('SYSTEM', 'SOFTWARE', 'SAM', 'SECURITY')
    PROFILES = r'HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList'

    def __init__(self, fs: GuestFS, user: str | None = None):
        self._fs = fs
        self.user = user  # whose keys HKEY_CURRENT_USER are
        self._hives: dict[str, Hive | None] = {}

    def key_exists(self, path: str) -> bool:
        return any(key is not None for _, key in self._find(path))

    def value(self, path: str, name: str) -> Value | None:
        for hive, key in self._find(path):
            if hive and key and (value := hive.value(key, name)) is not None:
                return value
        return None

    def _find(self, path: str) -> Iterator[tuple[Hive | None, Key | None]]:
        for file, inside in self._places(path):
            hive = self._hive(file)
            try:
                yield hive, hive.find(inside) if hive else None
            except HiveError as e:
                raise GuestFSError(f'{path}: the registry is damaged there ({e})') from e

    def _hive(self, file: str) -> Hive | None:
        if file not in self._hives:
            try:
                data = self._fs.read_bytes(file)
            except GuestFileNotFound:
                self._hives[file] = None
                return None
            logs = []
            for suffix in ('.LOG1', '.LOG2'):
                with contextlib.suppress(GuestFileNotFound):
                    logs.append(self._fs.read_bytes(file + suffix))
            try:
                current, applied = replay(data, logs)
                self._hives[file] = Hive(current)
            except HiveError as e:
                raise GuestFSError(f'{file}: {e}') from e
            if applied:
                log.info(f'{file}: {applied} change(s) taken from its transaction logs')
        return self._hives[file]

    def _places(self, path: str) -> list[tuple[str, str]]:
        """(hive file, key inside it) where ``path`` can be, in the order Windows looks."""
        root, _, rest = path.replace('/', '\\').strip('\\').partition('\\')
        root = self.ROOTS.get(root.upper(), root.upper())
        if root not in self.ROOTS.values() or not rest:
            raise ValueError(f'invalid registry path: {path}')
        first, _, below = rest.partition('\\')
        if root == 'HKLM':
            return [self._machine_place(path, first.upper(), below)]
        if root == 'HKCC':
            return self._places(rf'HKLM\SYSTEM\CurrentControlSet\Hardware Profiles\0001\{rest}')
        if root == 'HKCR':
            return [
                *self._profile_places(self._home(), rf'Software\Classes\{rest}'),
                *self._places(rf'HKLM\SOFTWARE\Classes\{rest}'),
            ]
        if root == 'HKCU':
            return self._profile_places(self._home(), rest)
        if first.upper() == '.DEFAULT':
            return [(f'{CONFIG}/DEFAULT', below)]
        sid, classes = re.subn('_classes$', '', first, flags=re.IGNORECASE)
        home = self._home_of(sid)
        return self._profile_places(home, rf'Software\Classes\{below}' if classes else below) if home else []

    def _machine_place(self, path: str, hive: str, below: str) -> tuple[str, str]:
        if hive not in self.MACHINE_HIVES:
            raise GuestFSUnsupported(f'{path}: HKLM\\{hive} exists only while Windows runs')
        control, _, key = below.partition('\\')
        if hive == 'SYSTEM' and control.lower() == 'currentcontrolset':
            select = self.value(r'HKLM\SYSTEM\Select', 'Current')
            number = int.from_bytes(select.data, 'little') if select else 1
            below = rf'ControlSet{number:03d}\{key}'
        return f'{CONFIG}/{hive}', below

    @staticmethod
    def _profile_places(home: str, key: str) -> list[tuple[str, str]]:
        if match := re.match(r'software\\classes(?:\\|$)', key, re.IGNORECASE):
            return [(f'{home}/AppData/Local/Microsoft/Windows/UsrClass.dat', key[match.end() :])]
        return [(f'{home}/NTUSER.DAT', key)]

    def _home_of(self, sid: str) -> str | None:
        value = self.value(rf'{self.PROFILES}\{sid}', 'ProfileImagePath')
        if value is None:
            return None
        home = str(value.typed).replace('\\', '/')
        return re.sub(
            '%system(drive|root)%',
            lambda m: DRIVE + ('/Windows' if m[1].lower() == 'root' else ''),
            home,
            flags=re.IGNORECASE,
        )

    def _home(self) -> str:
        if not self.user:
            raise GuestFSUnsupported('the keys of the current user need the name of the VM user')
        return f'{DRIVE}/Users/{self.user}'
