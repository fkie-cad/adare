"""The SMB share is mounted as soon as a Linux guest's network is up, without a fixed wait."""

import asyncio
import threading
from types import SimpleNamespace

import pytest

from adare.hypervisor.exceptions import HypervisorException
from adare.hypervisor.qemu.file_transfer import smb_strategy
from adare.hypervisor.qemu.file_transfer.smb_strategy import SMBStrategy

pytestmark = pytest.mark.unit


class Guest:
    """``failures`` mount attempts fail before one works."""

    def __init__(self, failures):
        self.failures, self.mounts = failures, 0

    async def run_command(self, command, stop_event=None):
        if 'mount -t cifs' not in command:
            return SimpleNamespace(returncode=0, stdout='//10.0.2.4/qemu on /adare type cifs', stderr='')
        self.mounts += 1
        failed = self.mounts <= self.failures
        return SimpleNamespace(returncode=32 if failed else 0, stdout='', stderr='Network is unreachable')


@pytest.fixture
def waits(monkeypatch):
    seen = []

    async def sleep(seconds):
        seen.append(seconds)

    monkeypatch.setattr(smb_strategy, 'asyncio', SimpleNamespace(sleep=sleep))
    return seen


def _mount(guest):
    context = SimpleNamespace(vm=guest, guest_platform='linux', user_interrupt_event=threading.Event())
    asyncio.run(SMBStrategy().post_boot_transfer(context))


def test_a_ready_guest_is_mounted_without_waiting(waits):
    guest = Guest(failures=0)
    _mount(guest)
    assert (guest.mounts, waits) == (1, [])


def test_a_guest_without_network_yet_is_tried_again(waits):
    guest = Guest(failures=3)
    _mount(guest)
    assert (guest.mounts, len(waits)) == (4, 3)


def test_a_mount_that_never_works_falls_back(waits, monkeypatch):
    monkeypatch.setattr(smb_strategy, '_LINUX_MOUNT_SECONDS', 0.0)
    fallbacks = []

    async def fallback(self, context):
        fallbacks.append(context)

    monkeypatch.setattr(SMBStrategy, '_fallback_to_qga', fallback)
    _mount(Guest(failures=99))
    assert len(fallbacks) == 1


def test_the_reason_is_kept(waits, monkeypatch):
    monkeypatch.setattr(smb_strategy, '_LINUX_MOUNT_SECONDS', 0.0)
    context = SimpleNamespace(vm=Guest(failures=99), user_interrupt_event=threading.Event())
    with pytest.raises(HypervisorException, match='Network is unreachable'):
        asyncio.run(SMBStrategy()._mount_smb_linux(context))
