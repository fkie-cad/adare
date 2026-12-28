"""Give a Windows ARM image the official graphics driver instead of the one from the UTM guest tools.

UTM's ``viogpudo.sys`` (22.7.38.43) answers the resource query of every PCI device, not only of the
graphics card, and uses the answer without looking whether there is one. Windows then crashes while it
sets up another virtio device in the same start. The driver of the virtio-win project has no such code.
Both are signed by Microsoft.
"""

import logging
import tempfile
from pathlib import Path

from adare.console import print_step
from adare.hypervisor.exceptions import HypervisorException
from adare.hypervisor.qemu.vm_creator.iso_utils import extract_virtio_driver
from adare.hypervisor.qemu.vm_creator.qga_utils import QgaError, qga_exec, qga_push_file

log = logging.getLogger(__name__)

_DRIVER_DIR = 'viogpudo/w11/ARM64'
_GUEST_DIR = r'C:\Windows\Temp\adare-viogpudo'
_PREPARE = f"New-Item -ItemType Directory -Force '{_GUEST_DIR}' | Out-Null"
# The old driver goes only after Windows has accepted the new one.
_SWAP = f"""
$old = @((Get-WindowsDriver -Online | Where-Object {{ $_.OriginalFileName -like '*viogpudo*' }}).Driver)
pnputil /add-driver '{_GUEST_DIR}\\viogpudo.inf' /install
if ($LASTEXITCODE -notin 0, 259, 3010) {{ exit 1 }}
$new = @((Get-WindowsDriver -Online | Where-Object {{ $_.OriginalFileName -like '*viogpudo*' }}).Driver)
if (-not ($new | Where-Object {{ $_ -notin $old }})) {{ 'Windows already had this driver'; exit 0 }}
foreach ($inf in $old) {{ if ($inf) {{ pnputil /delete-driver $inf /uninstall }} }}
Remove-Item -Recurse -Force '{_GUEST_DIR}'
exit 0
"""


def use_official_driver(qga_sock: Path) -> None:
    """Swap the driver in the running guest. A :func:`provision_creator.run_provision` hook.

    A failure is only reported: with UTM's driver an image works too, as long as no virtio device is new to it.
    """
    from adare.hypervisor.qemu.vm_creator.windows_creator import _ensure_virtio_win_iso

    try:
        files = extract_virtio_driver(_ensure_virtio_win_iso(), _DRIVER_DIR)
        _run(qga_sock, _PREPARE)
        with tempfile.TemporaryDirectory(prefix='adare-viogpudo-') as folder:
            for name, content in files.items():
                local = Path(folder) / name
                local.write_bytes(content)
                qga_push_file(qga_sock, local, f'{_GUEST_DIR}\\{name}')
        log.info('Graphics driver: %s', _run(qga_sock, _SWAP))
    except (HypervisorException, QgaError, OSError) as e:
        log.warning(f"The image keeps UTM's graphics driver: {e}")
        print_step(f"[yellow]The image keeps UTM's graphics driver[/yellow]: {e}")
        return
    print_step('Installed the official virtio graphics driver.')


def _run(qga_sock: Path, script: str) -> str:
    returncode, stdout, stderr = qga_exec(qga_sock, script, shell='powershell', timeout=600)
    if returncode != 0:
        raise QgaError(f'the driver installation ended with {returncode}: {(stdout or stderr).strip()[-300:]}')
    return stdout.strip()
