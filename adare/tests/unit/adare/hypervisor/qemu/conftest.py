"""Fakes for driving a real ``QEMUVM`` without libvirtd, a disk image or a guest."""

import asyncio
import base64
import json
import threading
from types import SimpleNamespace

import pytest


class FakeDomain:
    """libvirt domain stand-in: remembers the calls made on it, in order."""

    def __init__(self, libvirt):
        self._libvirt = libvirt
        self.calls: list[str] = []
        self.current = libvirt.VIR_DOMAIN_RUNNING
        self.shuts_down = True  # does the guest react to shutdown()?
        self.errors: dict[str, Exception] = {}

    def _call(self, name):
        self.calls.append(name)
        if name in self.errors:
            raise self.errors[name]

    def state(self):
        if 'state' in self.errors:
            raise self.errors['state']
        return (self.current, 0)

    def isActive(self):  # noqa: N802 -- libvirt's name
        return self.current not in (self._libvirt.VIR_DOMAIN_SHUTOFF, self._libvirt.VIR_DOMAIN_CRASHED)

    def create(self):
        self._call('create')
        self.current = self._libvirt.VIR_DOMAIN_RUNNING

    def shutdown(self):
        self._call('shutdown')
        if self.shuts_down:
            self.current = self._libvirt.VIR_DOMAIN_SHUTOFF

    def destroy(self):
        self._call('destroy')
        self.current = self._libvirt.VIR_DOMAIN_SHUTOFF

    def suspend(self):
        self._call('suspend')
        self.current = self._libvirt.VIR_DOMAIN_PAUSED

    def resume(self):
        self._call('resume')
        self.current = self._libvirt.VIR_DOMAIN_RUNNING

    def undefineFlags(self, flags):  # noqa: N802 -- libvirt's name
        self._call('undefine')


class FakeConnection:
    """libvirt connection stand-in knowing at most one domain."""

    def __init__(self, libvirt, domain=None):
        self._libvirt = libvirt
        self.domain = domain

    def lookupByName(self, name):  # noqa: N802 -- libvirt's name
        if self.domain is None or 'undefine' in self.domain.calls:
            raise self._libvirt.libvirtError('Domain not found')
        return self.domain


class FakeAgent:
    """Guest agent answering ``qemuAgentCommand``; records each request it got.

    A ``guest-exec`` ends at once with ``result`` = (exit code, stdout, stderr).
    ``handlers`` overrides the reply per command; a handler may raise.
    """

    def __init__(self):
        self.requests: list[dict] = []
        self.timeouts: list[int] = []
        self.result = (0, '', '')
        self.handlers = {}

    def __call__(self, domain, cmd_json, timeout, flags):
        request = json.loads(cmd_json)
        self.requests.append(request)
        self.timeouts.append(timeout)
        execute = request['execute']
        if execute in self.handlers:
            return json.dumps(self.handlers[execute](request.get('arguments', {})))
        if execute == 'guest-exec':
            return json.dumps({'return': {'pid': 4711}})
        if execute == 'guest-exec-status':
            code, out, err = self.result
            reply = {'exited': True, 'exitcode': code}
            if out:
                reply['out-data'] = base64.b64encode(out.encode()).decode()
            if err:
                reply['err-data'] = base64.b64encode(err.encode()).decode()
            return json.dumps({'return': reply})
        return json.dumps({'return': {}})

    def executed(self) -> list[str]:
        """Each command started in the guest: the shell line, or the decoded PowerShell script."""
        lines = []
        for request in self.requests:
            if request['execute'] == 'guest-exec':
                args = request['arguments']['arg']
                if args[0] == '-EncodedCommand':
                    lines.append(base64.b64decode(args[-1]).decode('utf-16le'))
                else:
                    lines.append(args[-1])
        return lines


class _InlineManager:
    async def run_async(self, func, *args, **kwargs):
        return await func(*args, **kwargs)


@pytest.fixture
def make_qemu_vm(tmp_path, monkeypatch):
    """Factory: a real ``QEMUVM`` on fakes. ``vm.fake_domain`` / ``vm.fake_agent`` steer it."""
    libvirt = pytest.importorskip('libvirt')
    libvirt_qemu = pytest.importorskip('libvirt_qemu')
    from adare.hypervisor.qemu.models import QEMUVMConfig
    from adare.hypervisor.qemu.vm import QEMUVM

    agent = FakeAgent()
    monkeypatch.setattr(libvirt_qemu, 'qemuAgentCommand', agent)

    def make(guest_os='linux', name='run-1'):
        disk = tmp_path / f'{name}-overlay-1.qcow2'
        disk.write_bytes(b'overlay')
        agent_socket = tmp_path / f'{name}.qga'
        agent_socket.touch()
        vm = object.__new__(QEMUVM)
        domain = FakeDomain(libvirt)
        vars(vm).update(
            vm_name=name,
            guest_os=guest_os,
            architecture='x86_64',
            machine='q35',
            username='adare',
            password='s3cret-pw',
            manager=_InlineManager(),
            config=QEMUVMConfig(
                vm_name=name,
                uuid='0' * 32,
                guest_os=guest_os,
                disk_path=str(disk),
                qmp_socket_path=str(tmp_path / f'{name}.qmp'),
                guest_agent_socket_path=str(agent_socket),
                virtiofs_enabled=False,
            ),
            _libvirt_domain=domain,
            _libvirt_conn=FakeConnection(libvirt, domain),
            _external_disk_path=None,
            _cached_guest_path=None,
            _path_discovery_attempted=True,
            _tablet_activated=True,
            _screen_width=None,
            _screen_height=None,
            fake_domain=domain,
            fake_agent=agent,
        )
        monkeypatch.setattr(vm, '_get_vm_config_path', lambda: tmp_path / f'{name}.json')
        return vm

    return make


@pytest.fixture
def qemu_vm(make_qemu_vm):
    return make_qemu_vm()


@pytest.fixture
def windows_vm(make_qemu_vm):
    return make_qemu_vm('windows11')


@pytest.fixture
def run_watched(monkeypatch):
    """Run an async scenario that may deadlock on the stderr-redirect lock; fails after ``limit`` seconds.

    A coroutine waiting for a lock its own event loop holds freezes that loop, so no
    asyncio timeout can fire. The scenario therefore gets a loop in its own thread,
    and a lock of its own, so a regression cannot freeze the rest of the suite.
    """
    from adare.hypervisor.qemu.libvirt_stderr_redirect import LibvirtStderrRedirect

    lock = threading.Lock()
    monkeypatch.setattr(LibvirtStderrRedirect, '_redirect_lock', lock)

    def run(scenario, limit=5.0):
        outcome = {}

        def target():
            try:
                outcome['result'] = asyncio.run(scenario())
            except BaseException as e:  # noqa: BLE001 -- re-raised in the test's thread below
                outcome['error'] = e

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        thread.join(limit)
        if thread.is_alive():
            lock.release()  # let the frozen loop go, so the process can exit
            pytest.fail(f'event loop frozen for {limit} s: the redirect lock was held across an await')
        if 'error' in outcome:
            raise outcome['error']
        return outcome['result']

    return run


@pytest.fixture
def run_recorder(monkeypatch):
    """Records ``subprocess.run`` argvs; ``replies`` maps an argv word to (rc, stdout, stderr) or a callable."""
    import subprocess

    recorder = SimpleNamespace(argvs=[], replies={})

    def fake_run(argv, check=False, **kwargs):
        recorder.argvs.append(list(argv))
        code, out, err = 0, '', ''
        for word, reply in recorder.replies.items():
            if word in argv:
                code, out, err = reply(argv) if callable(reply) else reply
                break
        if check and code:
            raise subprocess.CalledProcessError(code, argv, output=out, stderr=err)
        return subprocess.CompletedProcess(argv, code, out, err)

    monkeypatch.setattr(subprocess, 'run', fake_run)
    return recorder
