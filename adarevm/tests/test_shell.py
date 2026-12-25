"""execute_on_shell: what is started for each OS and privilege, output decoding, timeouts, logging.

Popen is faked, except in the one timeout test that starts a harmless ``sleep``.
"""

import logging
import os
import subprocess
import sys
import time

import pytest

from adarevm.automation import shell


class FakePopen:
    """Records what would be started; answers with ``out`` / ``err``."""

    calls: list[tuple] = []
    out = b''
    err = b''
    stdout = stderr = None
    returncode = 0
    pid = 4711

    def __init__(self, command, **kwargs):
        type(self).calls.append((command, kwargs))

    def communicate(self, timeout=None):
        return self.out, self.err

    def poll(self):
        return self.returncode


@pytest.fixture
def popen(monkeypatch):
    fake = type('Popen', (FakePopen,), {'calls': []})
    monkeypatch.setattr(shell, 'Popen', fake)
    return fake


@pytest.fixture
def guest(monkeypatch):
    """Pretend to run on another OS / as another user."""

    def pretend(system: str, elevated: bool):
        monkeypatch.setattr(shell.platform, 'system', lambda: system)
        monkeypatch.setattr(os, 'geteuid', lambda: 0 if elevated else 1000, raising=False)
        monkeypatch.setattr(shell, 'is_admin_windows', lambda: elevated)

    return pretend


def _started(popen):
    command, kwargs = popen.calls[-1]
    return command, bool(kwargs.get('shell'))


# --- what gets started: unchanged behavior ------------------------------------------------


@pytest.mark.parametrize(
    ('elevated', 'options', 'command', 'expected'),
    [
        (False, {}, ['ls', '-l'], (['ls', '-l'], False)),
        (False, {'shell': True}, 'ls | wc', ('ls | wc', True)),
        (False, {'shell': True}, ['ls', '-l'], ('ls -l', True)),
        (False, {'shell': True, 'admin': True}, 'id', ('sudo id', True)),
        (True, {'shell': True, 'admin': True}, 'id', ('sudo id', True)),
        (True, {'admin': True}, ['id', '-u'], (['id', '-u'], False)),  # already root
        # Without admin the root agent drops to the VM user. Known question: sudo's env_reset probably
        # discards the command's environment here; pinned until that is checked on a guest.
        (True, {}, ['ls', '-l'], ("sudo -u adare bash -c 'ls -l'", True)),
        (True, {'shell': True}, "echo 'a b'", ("sudo -u adare bash -c 'echo '\\''a b'\\'''", True)),
        (True, {'run_as_user': 'eve'}, ['id'], ("sudo -u eve bash -c 'id'", True)),
        (False, {'run_as_user': 'eve'}, ['id'], (['id'], False)),
    ],
)
def test_linux_command_line(popen, guest, elevated, options, command, expected):
    guest('Linux', elevated)
    shell.execute_on_shell(command, **options)
    assert _started(popen) == expected


POWERSHELL = ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command']


@pytest.mark.parametrize('elevated', [False, True])
def test_windows_shell_command_is_wrapped_in_powershell(popen, guest, elevated):
    guest('Windows', elevated)
    shell.execute_on_shell('Get-Date', shell=True)
    assert _started(popen) == ([*POWERSHELL, '& { Get-Date }'], True)


def test_windows_cmd_shell_gets_the_plain_string(popen, guest):
    guest('Windows', True)
    shell.execute_on_shell('dir', shell=True, powershell=False)
    assert _started(popen) == ('dir', True)


def test_windows_admin_in_an_elevated_agent_needs_no_wrapper(popen, guest):
    guest('Windows', True)
    shell.execute_on_shell('dir', shell=True, admin=True)
    assert _started(popen) == ([*POWERSHELL, '& { dir }'], True)


def test_windows_admin_without_elevation_uses_runas(popen, guest):
    guest('Windows', False)
    shell.execute_on_shell(["echo", "it's"], admin=True)
    command, used_shell = _started(popen)
    assert used_shell and command[:-1] == POWERSHELL
    assert '-Verb RunAs' in command[-1]
    assert "(echo it''s) >" in command[-1]


@pytest.mark.parametrize('command', [['tool', '-x'], 'tool -x'])
def test_windows_resolves_the_executable_on_the_commands_own_path(popen, guest, monkeypatch, command):
    import shutil

    searched = []

    def which(name, path=None):
        searched.append(path)
        return f'C:\\tools\\{name}.exe'

    monkeypatch.setattr(shutil, 'which', which)
    guest('Windows', True)
    shell.execute_on_shell(command, env={'Path': 'C:\\tools'}, inherit_env=False)
    assert _started(popen) == (['C:\\tools\\tool.exe', '-x'], False)
    assert searched == ['C:\\tools']


def test_cwd_and_environment_reach_the_process(popen, guest, monkeypatch, tmp_path):
    guest('Linux', False)
    monkeypatch.setenv('ADARE_TEST_INHERITED', 'yes')
    shell.execute_on_shell(['x'], cwd=tmp_path, env={'FOO': 'bar'})
    kwargs = popen.calls[-1][1]
    assert kwargs['cwd'] == tmp_path
    assert kwargs['env']['FOO'] == 'bar' and kwargs['env']['ADARE_TEST_INHERITED'] == 'yes'

    shell.execute_on_shell(['x'], env={'FOO': 'bar'}, inherit_env=False)
    assert popen.calls[-1][1]['env'] == {'FOO': 'bar'}


def test_result_of_a_failing_command(popen, guest):
    guest('Linux', False)
    popen.returncode, popen.out, popen.err = 3, b'out\r\n', b'err\r\n'
    assert shell.execute_on_shell(['x']) == {'returncode': 3, 'stdout': 'out\n', 'stderr': 'err\n'}


def test_background_process_that_exits_at_once_is_reported(popen, guest):
    guest('Linux', False)
    popen.returncode, popen.err = 127, b'not found'
    result = shell.execute_on_shell(['x'], background=True)
    assert result['background'] is False
    assert (result['returncode'], result['stderr']) == (127, 'not found')


def test_background_process_that_keeps_running_returns_its_pid(popen, guest):
    guest('Linux', False)
    popen.returncode = None
    result = shell.execute_on_shell(['x'], background=True)
    assert result['background'] is True and result['pid'] == popen.pid


# --- fixed behavior -----------------------------------------------------------------------


def test_linux_admin_list_command_uses_sudo_when_the_agent_is_not_root(popen, guest):
    guest('Linux', False)
    shell.execute_on_shell(['cat', '/etc/shadow'], admin=True)
    assert _started(popen) == (['sudo', 'cat', '/etc/shadow'], False)


def test_environment_values_are_never_logged(popen, guest, monkeypatch, caplog):
    guest('Linux', False)
    for name in list(os.environ):  # a failure prints the log: keep the real environment out of it
        monkeypatch.delenv(name)
    monkeypatch.setenv('ADARE_TEST_INHERITED_SECRET', 'inherited-s3cr3t')
    caplog.set_level(logging.DEBUG)

    shell.execute_on_shell(['x'], env={'API_TOKEN': 'passed-s3cr3t'})
    # how the agent calls it: the complete environment, already merged
    shell.execute_on_shell(['x'], env={**os.environ, 'API_TOKEN': 'passed-s3cr3t'}, inherit_env=False)

    assert 's3cr3t' not in caplog.text
    assert 'API_TOKEN' in caplog.text  # the overridden name stays visible for debugging
    assert 'ADARE_TEST_INHERITED_SECRET' not in caplog.text


def test_output_is_left_to_the_caller_to_log(popen, guest, caplog):
    guest('Linux', False)
    popen.out = b'some output'
    caplog.set_level(logging.DEBUG)
    shell.execute_on_shell(['x'])
    assert 'some output' not in caplog.text


def test_output_that_is_not_utf8_keeps_the_exit_code(popen, guest):
    guest('Linux', False)
    popen.out, popen.err = b'gr\xfc\xdfe', b'\xff'
    result = shell.execute_on_shell(['x'])
    assert result['returncode'] == 0
    assert result['stdout'].startswith('gr') and result['stdout'].endswith('e')


@pytest.mark.skipif(sys.platform == 'win32', reason='starts a POSIX shell')
def test_timeout_also_stops_what_the_shell_started(guest):
    guest(shell.platform.system(), False)
    start = time.monotonic()
    result = shell.execute_on_shell('echo before; sleep 20; true', shell=True, timeout=0.5)
    assert time.monotonic() - start < 10
    assert result['returncode'] == -1
    assert 'timed out after 0.5 seconds' in result['stderr']  # the host looks for this text
    assert result['stdout'] == 'before\n'


# --- the extracted helpers ----------------------------------------------------------------


def test_decode_falls_back_to_the_console_code_page(monkeypatch):
    monkeypatch.setattr(shell, '_fallback_encoding', lambda: 'cp850')
    assert shell._decode('größe\r\n'.encode()) == 'größe\n'
    assert shell._decode('größe'.encode('cp850')) == 'größe'
    assert shell._decode(b'') == shell._decode(None) == ''


def test_decode_never_fails(monkeypatch):
    monkeypatch.setattr(shell, '_fallback_encoding', lambda: 'utf-8')
    assert shell._decode(b'a\xffb') == 'a\ufffdb'
    monkeypatch.setattr(shell, '_fallback_encoding', lambda: 'no-such-codec')
    assert shell._decode(b'a\xffb') == 'a\ufffdb'


def test_build_command_does_not_change_the_callers_list(monkeypatch):
    import shutil

    monkeypatch.setattr(shutil, 'which', lambda name, path=None: f'C:\\{name}.exe')
    command = ['tool']
    built = shell.build_command(command, is_windows=True, elevated=True)
    assert built.command == ['C:\\tool.exe'] and command == ['tool']


def test_windows_timeout_kills_the_process_tree(monkeypatch):
    ran, killed = [], []
    monkeypatch.setattr(shell.subprocess, 'run', lambda command, **kwargs: ran.append(command))
    process = type('P', (), {'pid': 99, 'kill': lambda self: killed.append(True)})()
    shell._kill_tree(process, is_windows=True)
    assert ran == [['taskkill', '/PID', '99', '/T', '/F']] and killed


def test_a_child_that_survives_the_kill_does_not_block_the_result(monkeypatch, guest):
    """A detached grandchild can keep the pipes open: return what was read so far."""

    class Stuck(FakePopen):
        def communicate(self, timeout=None):
            assert timeout is not None, 'would wait forever'
            raise subprocess.TimeoutExpired('x', timeout, output=b'part')

    guest('Linux', False)
    monkeypatch.setattr(shell, 'Popen', Stuck)
    monkeypatch.setattr(shell, '_kill_tree', lambda process, is_windows: None)
    result = shell.execute_on_shell(['x'], timeout=1)
    assert result['returncode'] == -1 and result['stdout'] == 'part'


@pytest.mark.skipif(os.name != 'posix', reason='uses sh')
def test_background_process_can_still_write_after_the_call_returned(tmp_path):
    """Nobody reads its output any more; a closed or full pipe must not stop it."""
    done = tmp_path / 'done'
    command = f"sleep 0.4; head -c 300000 /dev/zero; echo late >&2; touch '{done}'"
    result = shell.execute_on_shell(command, shell=True, background=True)
    assert result['background'] is True
    deadline = time.monotonic() + 10
    while not done.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert done.exists()


@pytest.mark.skipif(os.name != 'posix', reason='uses sh')
def test_background_shell_that_leaves_a_child_behind_does_not_block(monkeypatch):
    monkeypatch.setattr(shell, 'DRAIN_SECONDS', 0.2)
    started = time.monotonic()
    result = shell.execute_on_shell('echo up; sleep 5 &', shell=True, background=True)
    assert time.monotonic() - started < 3
    assert (result['returncode'], result['background']) == (0, False)
