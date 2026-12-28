"""Keep messages to the guest agent below the size at which it hangs.

libvirt writes a message to the agent's socket. On macOS such a socket takes 8192 bytes
(``net.local.stream.sendspace``). libvirt never sends the rest of a longer message: the command times out,
and the agent is gone for some seconds, because it waits for the end of the message. Measured with libvirt
12.10 and QEMU 10.2: 8187 bytes work, 8218 hang. Linux hosts have larger buffers.
"""

import base64
import json
import sys
import uuid
from typing import Any

#: Longest message in bytes, None if there is no limit
MAX_MESSAGE: int | None = 8000 if sys.platform == 'darwin' else None

#: File content per message: base64 makes it a third longer, and the rest of the message needs some room
FILE_CHUNK = 64 * 1024 if MAX_MESSAGE is None else (MAX_MESSAGE - 300) // 4 * 3


def too_long(message: str) -> bool:
    return MAX_MESSAGE is not None and len(message.encode()) > MAX_MESSAGE


async def shorten_powershell(vm: Any, command: dict[str, Any]) -> dict[str, Any]:
    """The same ``guest-exec``, with a script that is too long for a message put into the guest as a file."""
    arguments = command['arguments']
    if not too_long(json.dumps(command)) or '-EncodedCommand' not in arguments['arg']:
        return command
    from adare.hypervisor.qemu.qga_file_transfer import QGAFileTransfer

    script = base64.b64decode(arguments['arg'][-1]).decode('utf-16le')
    script += '\nif (-not $?) { exit 1 }'  # what PowerShell does at the end of an encoded command, but not here
    path = rf'C:\Windows\Temp\adare_{uuid.uuid4().hex[:8]}.txt'
    await QGAFileTransfer(vm).write_file(path, script.encode())
    run = f"$c = [IO.File]::ReadAllText('{path}'); Remove-Item '{path}'; Invoke-Expression $c"
    encoded = base64.b64encode(run.encode('utf-16le')).decode()
    return {**command, 'arguments': {**arguments, 'arg': [*arguments['arg'][:-1], encoded]}}
