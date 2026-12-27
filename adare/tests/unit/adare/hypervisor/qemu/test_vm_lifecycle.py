"""QEMUVM start / stop / destroy / boot wait on a fake libvirt domain."""

import ast
import asyncio
import os
import time
from pathlib import Path

import pytest

import adare.hypervisor.qemu as qemu_package
from adare.hypervisor.exceptions import HypervisorException, VMAlreadyRunningException, VMStartException

pytestmark = pytest.mark.unit

libvirt = pytest.importorskip('libvirt')


class TestStop:
    @pytest.mark.asyncio
    async def test_graceful_stop(self, qemu_vm):
        assert await qemu_vm.stop(silent=True) == 0
        assert qemu_vm.fake_domain.calls == ['shutdown']

    @pytest.mark.asyncio
    async def test_a_guest_that_ignores_shutdown_is_forced_off(self, qemu_vm):
        qemu_vm.fake_domain.shuts_down = False
        assert await qemu_vm.stop(silent=True, timeout=0.2) == 0
        assert qemu_vm.fake_domain.calls == ['shutdown', 'destroy']

    @pytest.mark.asyncio
    async def test_force_skips_the_shutdown_request(self, qemu_vm):
        assert await qemu_vm.stop(silent=True, force=True) == 0
        assert qemu_vm.fake_domain.calls == ['destroy']

    @pytest.mark.asyncio
    async def test_an_already_stopped_vm_is_left_alone(self, qemu_vm):
        qemu_vm.fake_domain.current = libvirt.VIR_DOMAIN_SHUTOFF
        assert await qemu_vm.stop(silent=True) == 0
        assert qemu_vm.fake_domain.calls == []

    @pytest.mark.asyncio
    async def test_an_undefined_domain_counts_as_stopped(self, qemu_vm, monkeypatch):
        def missing():
            raise HypervisorException('no such domain')

        qemu_vm._libvirt_domain = None
        monkeypatch.setattr(qemu_vm, '_ensure_libvirt_domain', missing)
        assert await qemu_vm.stop(silent=True) == 0

    @pytest.mark.parametrize(
        ('error', 'expected'),
        [('domain is not running', 0), ('Domain not active', 0), ('internal error', 1)],
    )
    @pytest.mark.asyncio
    async def test_libvirt_errors(self, qemu_vm, error, expected):
        qemu_vm.fake_domain.errors['shutdown'] = libvirt.libvirtError(error)
        assert await qemu_vm.stop(silent=True) == expected

    @pytest.mark.asyncio
    async def test_a_domain_that_vanishes_while_waiting_is_destroyed(self, qemu_vm):
        domain = qemu_vm.fake_domain
        domain.shuts_down = False
        states = iter([(libvirt.VIR_DOMAIN_RUNNING, 0)])

        def state():
            try:
                return next(states)
            except StopIteration:
                raise libvirt.libvirtError('Domain not found') from None

        domain.state = state
        domain.errors['destroy'] = libvirt.libvirtError('domain is not running')
        assert await qemu_vm.stop(silent=True, timeout=5) == 0
        assert domain.calls == ['shutdown', 'destroy']


class TestStopKeepsTheLoopUsable:
    """A graceful stop takes up to a minute; the redirect lock must be free in between."""

    @staticmethod
    async def _during_stop(vm, action):
        vm.fake_domain.shuts_down = False
        stopping = asyncio.create_task(vm.stop(silent=True, timeout=1.0))
        await asyncio.sleep(0.2)
        assert not stopping.done()
        result = action()
        if asyncio.iscoroutine(result):
            result = await result
        assert vm.fake_domain.calls == ['shutdown']  # still waiting for the guest
        assert await stopping == 0
        return result

    def test_get_state(self, qemu_vm, run_watched):
        assert run_watched(lambda: self._during_stop(qemu_vm, qemu_vm.get_state)) == 'running'

    def test_a_second_signal_can_remove_the_domain(self, qemu_vm, run_watched, monkeypatch):
        from adare.hypervisor.qemu import run_resources

        other = type(qemu_vm.fake_domain)(libvirt)
        connection = type(qemu_vm._libvirt_conn)(libvirt, other)
        connection.close = lambda: None
        monkeypatch.setattr(libvirt, 'open', lambda uri: connection)
        assert run_watched(lambda: self._during_stop(qemu_vm, lambda: run_resources.destroy_run_domain('run-1')))
        assert other.calls == ['destroy', 'undefine']

    def test_a_key_press_reaches_the_guest(self, qemu_vm, run_watched, monkeypatch):
        """The host-side backend confirms the shutdown dialog with Enter while stop() waits."""
        import libvirt_qemu

        sent = []

        def monitor(domain, command, flags):
            sent.append(command)
            return '{"return": {}}'

        monkeypatch.setattr(libvirt_qemu, 'qemuMonitorCommand', monitor)
        key = {'type': 'key', 'data': {'down': True, 'key': {'type': 'qcode', 'data': 'ret'}}}
        assert run_watched(lambda: self._during_stop(qemu_vm, lambda: qemu_vm.send_qmp_keyboard([key])))
        assert len(sent) == 1


def test_the_redirect_lock_is_never_held_across_an_await():
    """The lock is a plain threading.Lock: suspended inside it, a coroutine freezes its own loop."""
    offenders = []
    for path in Path(qemu_package.__file__).parent.rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if not isinstance(node, ast.With):
                continue
            if not any('LibvirtStderrRedirect' in ast.dump(item.context_expr) for item in node.items):
                continue
            if any(isinstance(n, (ast.Await, ast.AsyncWith, ast.AsyncFor)) for b in node.body for n in ast.walk(b)):
                offenders.append(f'{path.name}:{node.lineno}')
    assert offenders == []


@pytest.fixture
def startable_vm(qemu_vm, monkeypatch):
    from adare.hypervisor.qemu.mixins import configuration

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(configuration, 'sweep_stale_sockets', lambda keep: None)
    monkeypatch.setattr(qemu_vm, '_define_libvirt_domain', lambda: qemu_vm.fake_domain)
    monkeypatch.setattr(asyncio, 'sleep', no_sleep)
    qemu_vm.fake_domain.current = libvirt.VIR_DOMAIN_SHUTOFF
    return qemu_vm


class TestStart:
    @pytest.mark.asyncio
    async def test_starts_a_stopped_domain_and_clears_its_old_sockets(self, startable_vm):
        assert await startable_vm.start(silent=True) == 0
        assert startable_vm.fake_domain.calls == ['create']
        assert not os.path.exists(startable_vm.config.guest_agent_socket_path)

    @pytest.mark.asyncio
    async def test_a_paused_leftover_is_destroyed_first(self, startable_vm):
        startable_vm.fake_domain.current = libvirt.VIR_DOMAIN_PAUSED
        assert await startable_vm.start(silent=True) == 0
        assert startable_vm.fake_domain.calls == ['destroy', 'create']

    @pytest.mark.asyncio
    async def test_a_running_vm(self, startable_vm):
        startable_vm.fake_domain.current = libvirt.VIR_DOMAIN_RUNNING
        assert await startable_vm.start(silent=True) == 0
        with pytest.raises(VMAlreadyRunningException):
            await startable_vm.start(silent=True, raise_if_running=True)
        assert startable_vm.fake_domain.calls == []

    @pytest.mark.asyncio
    async def test_a_missing_disk(self, startable_vm):
        os.remove(startable_vm.config.disk_path)
        with pytest.raises(VMStartException, match='disk not found'):
            await startable_vm.start(silent=True)

    @pytest.mark.asyncio
    async def test_libvirt_refusing_to_start(self, startable_vm):
        startable_vm.fake_domain.errors['create'] = libvirt.libvirtError('no KVM')
        with pytest.raises(VMStartException, match='no KVM'):
            await startable_vm.start(silent=True)

    @pytest.mark.asyncio
    async def test_a_domain_that_dies_right_after_the_start(self, startable_vm):
        startable_vm.fake_domain.create = lambda: None  # libvirt reports success, the state says otherwise
        with pytest.raises(VMStartException, match='failed to start'):
            await startable_vm.start(silent=True)


class TestDestroy:
    @pytest.mark.asyncio
    async def test_removes_domain_disk_config_and_sockets(self, qemu_vm):
        Path(qemu_vm._get_vm_config_path()).write_text('{}')
        assert await qemu_vm.destroy(silent=True) == 0
        assert qemu_vm.fake_domain.calls == ['destroy', 'undefine']
        assert not os.path.exists(qemu_vm.config.disk_path)
        assert not Path(qemu_vm._get_vm_config_path()).exists()
        assert not os.path.exists(qemu_vm.config.guest_agent_socket_path)

    @pytest.mark.asyncio
    async def test_a_disk_that_is_gone_already(self, qemu_vm):
        os.remove(qemu_vm.config.disk_path)
        assert await qemu_vm.destroy(silent=True) == 0

    @pytest.mark.asyncio
    async def test_a_base_disk_is_refused_before_anything_is_removed(self, qemu_vm, tmp_path):
        base = tmp_path / 'Windows11-base.qcow2'
        base.write_bytes(b'base')
        qemu_vm.config.disk_path = str(base)
        with pytest.raises(RuntimeError, match='Refusing to delete potential base disk'):
            await qemu_vm.destroy(silent=True)
        assert base.read_bytes() == b'base'
        assert qemu_vm.fake_domain.calls == []  # neither stopped nor undefined

    @pytest.mark.asyncio
    async def test_a_domain_that_cannot_be_undefined_keeps_its_disk(self, qemu_vm):
        qemu_vm.fake_domain.errors['undefine'] = libvirt.libvirtError('busy')
        with pytest.raises(libvirt.libvirtError):
            await qemu_vm.destroy(silent=True)
        assert os.path.exists(qemu_vm.config.disk_path)


class TestWaitUntilFullyBooted:
    @pytest.fixture
    def booting_vm(self, qemu_vm):
        qemu_vm._path_discovery_attempted = False
        return qemu_vm

    @pytest.mark.asyncio
    async def test_discovers_path_and_xauthority(self, booting_vm):
        booting_vm.fake_agent.result = (0, '/usr/bin:/home/adare/.local/bin\n', '')
        assert await booting_vm.wait_until_fully_booted(timeout=5) is True
        assert booting_vm._cached_guest_path == '/usr/bin:/home/adare/.local/bin'
        assert booting_vm._cached_xauthority == '/usr/bin:/home/adare/.local/bin'  # the fake's one answer

    @pytest.mark.asyncio
    async def test_no_xauthority_is_an_error_unless_the_host_drives_the_gui(self, booting_vm):
        assert await booting_vm.wait_until_fully_booted(timeout=5, skip_x11_discovery=True) is True
        booting_vm._path_discovery_attempted = False
        with pytest.raises(RuntimeError, match='XAUTHORITY not found'):
            await booting_vm.wait_until_fully_booted(timeout=5)

    @pytest.mark.asyncio
    async def test_retries_until_the_agent_answers(self, booting_vm):
        answers = iter([libvirt.libvirtError('Guest agent is not connected')])

        def guest_exec(_arguments):
            for error in answers:
                raise error
            return {'return': {'pid': 1}}

        booting_vm.fake_agent.handlers['guest-exec'] = guest_exec
        assert await booting_vm.wait_until_fully_booted(timeout=10, skip_x11_discovery=True) is True

    @pytest.mark.asyncio
    async def test_gives_up_after_the_timeout(self, booting_vm):
        def not_connected(_arguments):
            raise libvirt.libvirtError('Guest agent is not connected')

        booting_vm.fake_agent.handlers['guest-exec'] = not_connected
        started = time.monotonic()
        assert await booting_vm.wait_until_fully_booted(timeout=0.3) is False
        assert time.monotonic() - started < 3


class TestHostInput:
    @pytest.fixture
    def sent(self, qemu_vm, monkeypatch):
        """The input events sent to QEMU, one list per QMP command."""
        batches = []

        async def send(command):
            batches.append(command['arguments']['events'])
            return {'return': {}}

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr(qemu_vm, '_send_qmp_command', send)
        monkeypatch.setattr(asyncio, 'sleep', no_sleep)
        return batches

    def test_pixels_map_to_the_tablet_range(self, qemu_vm):
        with pytest.raises(RuntimeError, match='resolution unknown'):
            qemu_vm._normalize_coordinates(1, 1)
        qemu_vm.update_screen_resolution(1920, 1080)
        assert qemu_vm._normalize_coordinates(960, 540) == (16383, 16383)
        assert qemu_vm._normalize_coordinates(-5, 99999) == (0, 32767)

    @pytest.mark.asyncio
    async def test_a_drag_presses_moves_in_steps_and_releases(self, qemu_vm, sent):
        qemu_vm.update_screen_resolution(1000, 1000)
        assert await qemu_vm.send_qmp_mouse_drag(0, 0, 1000, 500)
        buttons = [(i, e['data']['down']) for i, batch in enumerate(sent) for e in batch if e['type'] == 'btn']
        assert buttons == [(1, True), (len(sent) - 1, False)]
        xs = [batch[0]['data']['value'] for batch in sent[2:-1]]
        assert len(xs) == 25 and xs == sorted(xs) and xs[-1] == 32767

    @pytest.mark.asyncio
    @pytest.mark.parametrize('failing', [2, 10])  # the press itself, a move
    async def test_a_drag_that_breaks_off_releases_the_button(self, qemu_vm, monkeypatch, failing):
        sent = []

        async def send(command):
            sent.append(command['arguments']['events'])
            return {'error': 'refused'} if len(sent) == failing else {'return': {}}

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr(qemu_vm, '_send_qmp_command', send)
        monkeypatch.setattr(asyncio, 'sleep', no_sleep)
        qemu_vm.update_screen_resolution(1000, 1000)
        assert await qemu_vm.send_qmp_mouse_drag(0, 0, 900, 900) is False
        assert len(sent) == failing + 1
        assert sent[-1] == [{'type': 'btn', 'data': {'button': 'left', 'down': False}}]

    @pytest.mark.asyncio
    async def test_a_cancelled_drag_releases_the_button(self, qemu_vm, sent, monkeypatch):
        async def cancelled(seconds):
            if seconds == 0.02:
                raise asyncio.CancelledError

        monkeypatch.setattr(asyncio, 'sleep', cancelled)
        qemu_vm.update_screen_resolution(1000, 1000)
        with pytest.raises(asyncio.CancelledError):
            await qemu_vm.send_qmp_mouse_drag(0, 0, 900, 900)
        assert sent[-1] == [{'type': 'btn', 'data': {'button': 'left', 'down': False}}]

    @pytest.mark.asyncio
    async def test_scroll_is_one_wheel_press_per_notch(self, qemu_vm, sent):
        assert await qemu_vm.send_qmp_scroll(0) and sent == []
        assert await qemu_vm.send_qmp_scroll(-2)
        assert [(e['data']['button'], e['data']['down']) for e in sent[0]] == [
            ('wheel-down', True),
            ('wheel-down', False),
        ] * 2
