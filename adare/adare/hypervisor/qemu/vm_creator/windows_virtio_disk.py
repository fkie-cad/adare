"""Move a finished Windows ARM disk from NVMe to virtio.

QEMU cannot save the state of a VM with an NVMe disk, so such a VM has no checkpoints. Windows Setup
needs NVMe on ARM, because it has no driver for virtio disks. The guest tools bring one (``viostor``),
but Windows loads a disk driver at boot only after it has seen such a disk. So the installed system
boots once with a small virtio disk beside its own, and then from virtio. The first of these starts also
swaps the graphics driver (see ``windows_graphics_driver``).

The disk still boots from NVMe afterwards: an ADARE that does not know about this runs it as before.
"""

import logging
import tempfile
from pathlib import Path
from typing import Any

from adare.console import print_step
from adare.hypervisor.exceptions import HypervisorException
from adare.types.environment import ProvisionCommand

log = logging.getLogger(__name__)

_SECOND_DISK_BYTES = 64 * 1024 * 1024

# StartOverride keeps drivers that the hardware did not need out of the boot, whatever Start says.
LOAD_DRIVER_AT_BOOT = ProvisionCommand(
    name='virtio disk driver loads at boot',
    shell='powershell',
    timeout_minutes=15,
    command=(
        "$key = 'HKLM:\\SYSTEM\\CurrentControlSet\\Services\\viostor'; "
        'for ($i = 0; $i -lt 120; $i++) { '
        "$disk = Get-CimInstance Win32_DiskDrive | Where-Object { $_.PNPDeviceID -like '*VIRTIO*' }; "
        'if ($disk -and (Test-Path $key)) { '
        'Set-ItemProperty $key Start 0; '
        'Remove-Item "$key\\StartOverride" -Recurse -ErrorAction SilentlyContinue; exit 0 }; '
        'Start-Sleep -Seconds 5 }; '
        "[Console]::Error.WriteLine('Windows found no driver for the virtio disk (viostor)'); exit 1"
    ),
)


def move_to_virtio(disk: Path, dest_disk: Path, checks: list[ProvisionCommand], **options: Any) -> bool:
    """Run *checks* on a copy of *disk* that boots from virtio, and store it as *dest_disk*.

    Args:
        options: For :func:`provision_creator.run_provision`.

    Returns:
        False if Windows does not start from virtio; *dest_disk* does not exist then.
    """
    from adare.hypervisor.qemu.vm_creator.provision_creator import run_provision
    from adare.hypervisor.qemu.vm_creator.windows_graphics_driver import use_official_driver

    with_driver = disk.with_name(f'{disk.stem}.virtio.qcow2')
    with_driver.unlink(missing_ok=True)
    try:
        with tempfile.NamedTemporaryFile(suffix='.raw') as second:
            second.truncate(_SECOND_DISK_BYTES)
            run_provision(
                disk,
                with_driver,
                [LOAD_DRIVER_AT_BOOT],
                title='Virtio disk driver',
                second_disk=Path(second.name),
                flatten=False,
                after_commands=use_official_driver,
                **options,
            )
        run_provision(with_driver, dest_disk, checks, title='ADARE readiness check', disk_bus='virtio', **options)
    except HypervisorException as e:
        dest_disk.unlink(missing_ok=True)
        log.warning(f'{disk.name} stays on NVMe, so its VMs have no checkpoints: {e}')
        print_step(f'[yellow]Windows does not start from a virtio disk, so it stays on NVMe[/yellow]: {e}')
        return False
    finally:
        with_driver.unlink(missing_ok=True)
    return True
