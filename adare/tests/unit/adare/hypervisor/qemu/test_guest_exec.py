"""Running guest commands through the guest agent: the command line, the reply, the event loop."""

import asyncio
import base64
import threading
import time

import pytest

from adare.hypervisor.exceptions import HypervisorException

pytestmark = pytest.mark.unit

libvirt = pytest.importorskip('libvirt')


def _script(vm, command, **options) -> str:
    """The PowerShell script a Windows guest gets for *command*."""
    program, flag, encoded = vm._build_guest_command_args(command, **options)
    assert (program, flag) == ('powershell.exe', '-EncodedCommand')
    return base64.b64decode(encoded).decode('utf-16le')


class TestLinuxCommandLine:
    def test_plain_and_working_directory(self, qemu_vm):
        assert qemu_vm._build_guest_command_args('ls') == ['/bin/bash', '-c', 'ls']
        assert qemu_vm._build_guest_command_args('ls', cwd='/tmp')[-1] == 'cd /tmp && ls'

    def test_redirects_append(self, qemu_vm):
        args = qemu_vm._build_guest_command_args('run', redirect_stdout='/o', redirect_stderr='/e')
        assert args[-1] == 'run 2>>/e 1>>/o'

    def test_admin_keeps_quotes_and_the_gui_environment(self, qemu_vm):
        command = qemu_vm._build_guest_command_args("echo 'a b'", admin=True)[-1]
        assert command.startswith('sudo env "PATH=$PATH" "DISPLAY=$DISPLAY"')
        assert command.endswith("""bash -c 'echo '"'"'a b'"'"''""")

    def test_use_cmd_is_not_supported(self, qemu_vm):
        with pytest.raises(NotImplementedError):
            qemu_vm._build_guest_command_args('dir', use_cmd=True)


class TestWindowsCommandLine:
    def test_plain_and_working_directory(self, windows_vm):
        assert _script(windows_vm, 'Get-Date') == 'Get-Date'
        assert _script(windows_vm, 'Get-Date', cwd='C:\\x') == 'cd C:\\x; Get-Date'

    def test_background_starts_a_process(self, windows_vm):
        script = _script(
            windows_vm,
            'C:\\py.exe -m adarevm',
            background=True,
            binary_is_filepath=True,
            redirect_stdout='C:\\o',
            redirect_stderr='C:\\e',
        )
        assert ' '.join(script.split()) == (
            'Start-Process -FilePath C:\\py.exe -ArgumentList "-m adarevm" '
            '-RedirectStandardError C:\\e -RedirectStandardOutput C:\\o -WindowStyle Hidden'
        )

    TOOLS = r'C:\adare\project_shared\tools;C:\adare\shared\tools'

    @pytest.mark.parametrize('guest_path', [r'C:\Windows;C:\Tools', 'C:\\Windows;C:\\Tools;'])
    def test_injected_path_keeps_every_directory(self, windows_vm, guest_path):
        windows_vm._cached_guest_path = guest_path
        script = _script(windows_vm, 'py.exe', inject_user_path=True)
        assert script == rf"$env:Path += ';C:\Windows;C:\Tools;{self.TOOLS}'; & py.exe"

    def test_injected_path_without_a_discovered_one(self, windows_vm):
        script = _script(windows_vm, 'py.exe -m x', inject_user_path=True, background=True, hidden_window=False)
        assert script.startswith(f"$env:Path += ';{self.TOOLS}'; Start-Process")

    def test_background_without_arguments(self, windows_vm):
        assert _script(windows_vm, 'calc', background=True, hidden_window=False).split() == ['Start-Process', 'calc']


class TestExecute:
    @pytest.mark.asyncio
    async def test_returns_exit_code_and_output(self, qemu_vm):
        qemu_vm.fake_agent.result = (3, 'out ü', 'err')
        result = await qemu_vm.run_command('job')
        assert (result.returncode, result.stdout, result.stderr) == (3, 'out ü', 'err')
        assert qemu_vm.fake_agent.executed() == ['job']

    @pytest.mark.asyncio
    async def test_environment_is_only_sent_to_linux(self, qemu_vm, make_qemu_vm):
        await qemu_vm.run_command('job')
        assert 'DISPLAY=:0' in qemu_vm.fake_agent.requests[0]['arguments']['env']
        await make_qemu_vm('windows11', 'run-2').run_command('job')
        assert 'env' not in qemu_vm.fake_agent.requests[-2]['arguments']

    @pytest.mark.asyncio
    async def test_background_does_not_wait(self, qemu_vm):
        assert (await qemu_vm.run_command('job &', background=True)).stdout == 'Started with PID 4711'
        assert [r['execute'] for r in qemu_vm.fake_agent.requests] == ['guest-exec']

    @pytest.mark.asyncio
    async def test_a_stopped_vm_or_a_missing_socket(self, qemu_vm, tmp_path):
        qemu_vm.config.guest_agent_socket_path = str(tmp_path / 'gone')
        assert (await qemu_vm.run_command('job')).stderr == 'Guest agent socket not found'
        qemu_vm.fake_domain.current = libvirt.VIR_DOMAIN_SHUTOFF
        assert (await qemu_vm.run_command('job')).stderr == 'VM not running'

    @pytest.mark.asyncio
    async def test_timeout_and_cancel(self, qemu_vm):
        qemu_vm.fake_agent.handlers['guest-exec-status'] = lambda _: {'return': {'exited': False}}
        result = await qemu_vm.run_command('job', timeout=0.1)
        assert (result.returncode, result.stderr) == (-1, 'Timeout')
        stop = threading.Event()
        stop.set()
        assert (await qemu_vm.run_command('job', stop_event=stop)).stderr == 'Cancelled'


class TestLogs:
    """The experiment log is kept and shared: no guest password, no kilobytes of base64."""

    @pytest.fixture(autouse=True)
    def _debug(self, caplog):
        caplog.set_level('DEBUG')

    @pytest.mark.asyncio
    async def test_no_password_in_any_form(self, windows_vm, caplog):
        await windows_vm.run_command('powercfg /change x 0', run_as_user=True)
        (script,) = windows_vm.fake_agent.executed()
        assert windows_vm.password in script  # the task scheduler needs it
        encoded = base64.b64encode(script.encode('utf-16le')).decode()
        assert 'powercfg /change x 0' in caplog.text
        assert windows_vm.password not in caplog.text
        assert encoded[:60] not in caplog.text

    @pytest.mark.asyncio
    async def test_long_commands_are_shortened(self, qemu_vm, caplog):
        await qemu_vm.run_command('echo ' + 'x' * 5000)
        assert 'echo xxx' in caplog.text
        assert 'x' * 500 not in caplog.text

    @pytest.mark.asyncio
    async def test_encoded_commands_are_not_logged(self, windows_vm, caplog):
        await windows_vm.run_command('powershell.exe -EncodedCommand ' + 'QUJD' * 30)
        assert 'QUJDQUJD' not in caplog.text


class TestAgentErrors:
    @pytest.mark.parametrize(
        ('failure', 'expected'),
        [
            (libvirt.libvirtError('Guest agent is not connected'), 'Libvirt error: Guest agent is not connected'),
            (OSError('gone'), 'Error: gone'),
            (AttributeError('no module'), 'Error: no module'),
        ],
    )
    @pytest.mark.asyncio
    async def test_failures_become_an_error_reply(self, qemu_vm, failure, expected):
        def fail(_arguments):
            raise failure

        qemu_vm.fake_agent.handlers['guest-ping'] = fail
        assert await qemu_vm._send_qga_command_via_libvirt({'execute': 'guest-ping'}) == {'error': {'desc': expected}}

    @pytest.mark.asyncio
    async def test_a_missing_domain(self, qemu_vm, monkeypatch):
        def missing():
            raise HypervisorException('undefined')

        monkeypatch.setattr(qemu_vm, '_ensure_libvirt_domain', missing)
        reply = await qemu_vm._send_qga_command_via_libvirt({'execute': 'guest-ping'})
        assert reply == {'error': {'desc': 'Domain not available: undefined'}}

    @pytest.mark.asyncio
    async def test_a_reply_that_is_not_json(self, qemu_vm, monkeypatch):
        import libvirt_qemu

        monkeypatch.setattr(libvirt_qemu, 'qemuAgentCommand', lambda *args: 'nope')
        reply = await qemu_vm._send_qga_command_via_libvirt({'execute': 'guest-ping'})
        assert reply['error']['desc'].startswith('Invalid JSON')

    @pytest.mark.asyncio
    async def test_the_timeout_reaches_libvirt(self, qemu_vm):
        await qemu_vm._send_qga_command_via_libvirt({'execute': 'guest-ping'})
        await qemu_vm._send_qga_command_via_libvirt({'execute': 'guest-ping'}, timeout=60)
        assert qemu_vm.fake_agent.timeouts == [5, 60]


class TestLoopStaysResponsive:
    @staticmethod
    async def _longest_gap(work):
        """The longest time the event loop did not run while *work* was in flight."""
        gaps = []
        task = asyncio.create_task(work())
        last = time.monotonic()
        while not task.done():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now
        await task
        return max(gaps)

    def test_a_slow_agent_does_not_block_the_loop(self, qemu_vm, run_watched):
        def slow(_arguments):
            time.sleep(0.6)
            return {'return': {}}

        qemu_vm.fake_agent.handlers['guest-ping'] = slow
        ping = lambda: qemu_vm._send_qga_command_via_libvirt({'execute': 'guest-ping'})  # noqa: E731
        assert run_watched(lambda: self._longest_gap(ping)) < 0.4

    def test_a_command_waits_for_another_vms_slow_agent_off_the_loop(self, qemu_vm, make_qemu_vm, run_watched):
        """The redirect lock is shared by all VMs of the process."""
        other = make_qemu_vm(name='run-2')

        def slow(_arguments):
            time.sleep(0.6)
            return {'return': {}}

        qemu_vm.fake_agent.handlers['guest-file-write'] = slow

        async def both():
            await asyncio.gather(
                other._send_qga_command_via_libvirt({'execute': 'guest-file-write'}), qemu_vm.run_command('job')
            )

        assert run_watched(lambda: self._longest_gap(both)) < 0.4
