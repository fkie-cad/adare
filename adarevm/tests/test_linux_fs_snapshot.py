"""The Linux snapshot: every legal file name survives, errors keep the error that caused them."""

import json
import shutil
import subprocess
import sys
import types

import pytest

from adarevm.core.server import AdareVMServer
from adarevm.core.tools import file_tools
from adarevm.platforms import linux_fs_snapshot
from adarevm.platforms.linux_fs_snapshot import LinuxFSSnapshot, LinuxFSSnapshotException


def _output(*paths: bytes) -> bytes:
    return b''.join(b'1700000003.5000000000|1700000002.25|1700000001.0|5|%s\0' % path for path in paths)


@pytest.fixture
def find(monkeypatch):
    """Fakes ``find``: set ``.stdout``, then look at ``.args`` / ``.kwargs``."""
    fake = types.SimpleNamespace(stdout=b'', returncode=0, args=None, kwargs=None)

    def run(args, **kwargs):
        fake.args, fake.kwargs = args, kwargs
        return subprocess.CompletedProcess(args, fake.returncode, stdout=fake.stdout)

    monkeypatch.setattr(linux_fs_snapshot.subprocess, 'run', run)
    return fake


def test_entry_format(find):
    find.stdout = _output(b'/a')
    assert LinuxFSSnapshot.get_snapshot() == {
        '/a': {
            'size': 5,
            'mtime': 1700000003.5,
            'timestamps': {'modified': 1700000003.5, 'accessed': 1700000002.25, 'changed': 1700000001.0},
        }
    }


@pytest.mark.parametrize(
    ('raw', 'name'),
    [
        (b'/a|b.txt', '/a|b.txt'),
        (b'/two\nlines', '/two\nlines'),
        (b'/ends with space ', '/ends with space '),
        ('/größe'.encode(), '/größe'),
        (b'/latin1-\xe4', '/latin1-\\xe4'),
    ],
)
def test_every_legal_file_name_is_listed(find, raw, name):
    find.stdout = _output(raw, b'/other')
    snapshot = LinuxFSSnapshot.get_snapshot()
    assert set(snapshot) == {name, '/other'}
    json.dumps(snapshot).encode()  # what the agent sends


def test_the_root_is_one_argument_and_no_shell_is_involved(find):
    LinuxFSSnapshot.get_snapshot('/home/u/My Files; true')
    assert isinstance(find.args, list) and find.args[:2] == ['find', '/home/u/My Files; true']
    assert not find.kwargs.get('shell')


def test_virtual_filesystems_are_pruned(find):
    LinuxFSSnapshot.get_snapshot()
    prune = find.args[find.args.index('(') + 1 : find.args.index(')')]
    assert prune == ['-path', '/proc', '-o', '-path', '/sys', '-o', '-path', '/dev', '-o', '-path', '/run']
    assert find.args[find.args.index(')') + 1 : find.args.index(')') + 3] == ['-prune', '-o']


def test_unreadable_entries_are_counted_not_hidden(find):
    find.stdout = b'garbage\0' + _output(b'/a') + b'x|1|1|1|/b\0'
    files, skipped = LinuxFSSnapshot.collect()
    assert (list(files), skipped) == (['/a'], 2)


@pytest.mark.parametrize(
    "cause",
    [subprocess.TimeoutExpired("find", 600), subprocess.SubprocessError("boom"), OSError("no find")],
)
def test_snapshot_error_is_chained_to_its_cause(monkeypatch, cause):
    def fail(*args, **kwargs):
        raise cause

    monkeypatch.setattr(linux_fs_snapshot.subprocess, "run", fail)
    with pytest.raises(LinuxFSSnapshotException) as exc:
        LinuxFSSnapshot.get_snapshot("/tmp")
    assert exc.value.__cause__ is cause


def test_bad_numeric_field_is_chained():
    with pytest.raises(ValueError, match="numeric fields") as exc:
        LinuxFSSnapshot._parse_entry(b"x|1|1|1|/a")
    assert isinstance(exc.value.__cause__, ValueError)


@pytest.mark.asyncio
async def test_the_tool_uses_the_hosts_timeout_and_reports_skipped_entries(find, monkeypatch):
    async def send_event(websocket, event_type, data):
        pass

    server = AdareVMServer()
    server.send_event = send_event
    monkeypatch.setattr(file_tools.platform, 'system', lambda: 'Linux')
    find.stdout = _output(b'/a') + b'garbage\0'
    result = await server._get_filesystem_snapshot(None, root_path='/data', timeout=1200.0)

    assert find.args[1] == '/data' and find.kwargs['timeout'] == 1200.0
    assert result['status'] == 'success'
    assert (result['file_count'], result['skipped_count']) == (1, 1)


@pytest.mark.skipif(sys.platform != 'linux' or not shutil.which('find'), reason='needs GNU find')
def test_with_the_real_find(tmp_path):
    for name in ('plain', 'a|b', 'two\nlines', 'My File'):
        (tmp_path / name).write_text('12345')
    (tmp_path / 'dir').mkdir()
    snapshot = LinuxFSSnapshot.get_snapshot(str(tmp_path))
    assert set(snapshot) == {str(tmp_path / name) for name in ('plain', 'a|b', 'two\nlines', 'My File')}
    entry = snapshot[str(tmp_path / 'plain')]
    assert entry['size'] == 5
    assert entry['mtime'] == pytest.approx((tmp_path / 'plain').stat().st_mtime)
