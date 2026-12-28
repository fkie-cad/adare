"""Messages to the guest agent stay below the size at which it hangs on a macOS host."""

import asyncio
import base64
import json

import pytest

from adare.hypervisor.qemu import agent_messages, qga_file_transfer
from adare.hypervisor.qemu.agent_messages import shorten_powershell

pytestmark = pytest.mark.unit

LIMIT = 8000


class Guest:
    """Keeps what is written to its files, and what was sent."""

    guest_os = 'windows'

    def __init__(self, fails_at=None):
        self.files, self.sent, self.fails_at = {}, [], fails_at

    async def _send_qga_command_via_libvirt(self, command, timeout=5):
        self.sent.append(command)
        name, arguments = command['execute'], command['arguments']
        if name == self.fails_at:
            return {'error': {'desc': 'permission denied'}}
        if name == 'guest-file-open':
            self.files[arguments['path']] = b''
            return {'return': 1}
        if name == 'guest-file-write':
            data = base64.b64decode(arguments['buf-b64'])
            self.files[next(iter(self.files))] += data
            return {'return': {'count': len(data)}}
        return {'return': {}}


@pytest.fixture(autouse=True)
def macos(monkeypatch):
    monkeypatch.setattr(agent_messages, 'MAX_MESSAGE', LIMIT)
    monkeypatch.setattr(qga_file_transfer, 'FILE_CHUNK', (LIMIT - 300) // 4 * 3)


def _powershell(script):
    encoded = base64.b64encode(script.encode('utf-16le')).decode()
    arguments = {'path': 'powershell.exe', 'arg': ['-EncodedCommand', encoded], 'capture-output': True}
    return {'execute': 'guest-exec', 'arguments': arguments}


def _script(command):
    return base64.b64decode(command['arguments']['arg'][-1]).decode('utf-16le')


def test_a_short_script_is_sent_as_it_is():
    guest, command = Guest(), _powershell("'hi'")
    assert asyncio.run(shorten_powershell(guest, command)) is command
    assert guest.sent == []


def test_a_long_script_goes_into_the_guest_as_a_file():
    guest, script = Guest(), "'ä€'; " + '#' + 'x' * 20000
    short = asyncio.run(shorten_powershell(guest, _powershell(script)))
    (path, content), *_ = guest.files.items()
    assert content.decode() == script + '\nif (-not $?) { exit 1 }'  # a failed last step still ends with 1
    assert path in _script(short) and f"Remove-Item '{path}'" in _script(short)
    assert short['arguments']['capture-output'] is True
    assert max(len(json.dumps(command)) for command in [*guest.sent, short]) <= LIMIT


def test_a_script_that_cannot_be_written_is_not_run():
    with pytest.raises(qga_file_transfer.HypervisorException):
        asyncio.run(shorten_powershell(Guest(fails_at='guest-file-close'), _powershell('x' * 20000)))


def test_hosts_with_larger_buffers_send_everything_directly(monkeypatch):
    monkeypatch.setattr(agent_messages, 'MAX_MESSAGE', None)
    guest, command = Guest(), _powershell('x' * 20000)
    assert asyncio.run(shorten_powershell(guest, command)) is command
