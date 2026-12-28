"""Post-install interactive session -- boots a finished VM disk for manual customization."""

import logging
import platform
import sys
import time
import uuid
from pathlib import Path

from adare.config.configdirectory import QEMU_STATE_DIR
from adare.console import console, print_section, print_step
from adare.hypervisor.qemu.firmware import find_ovmf_firmware
from adare.hypervisor.qemu.socket_paths import PORTABLE_SOCKET_PATH_MAX
from adare.hypervisor.qemu.vm_creator.base_creator import VMCreationError
from adare.hypervisor.qemu.vm_creator.disk_helpers import disk_device_args
from adare.hypervisor.qemu.vm_creator.extend_console import _confirm, run_extend_console
from adare.hypervisor.qemu.vm_creator.os_catalog import OsDefinition
from adare.hypervisor.qemu.vm_creator.progress import qemu_stderr, start_qemu
from adare.hypervisor.qemu.vm_creator.qmp_utils import (
    qemu_params_for_arch,
    wait_for_input_or_exit,
)

log = logging.getLogger(__name__)


class InteractiveSessionError(VMCreationError):
    """Raised when the post-install interactive session fails."""

    def __init__(self, detail: str):
        super().__init__(f"Interactive: {detail}")


def _interactive_socket(disk_path: Path, kind: str) -> Path:
    """Unix socket path for an interactive-session channel (`kind` = 'qmp'/'qga').

    Co-located with the disk when it fits the Unix socket limit; otherwise
    falls back to ADARE's managed run dir so long temp-disk paths (e.g.
    `env extend` under macOS's /var/folders/... TMPDIR) don't blow the limit.
    """
    preferred = disk_path.parent / f'.{disk_path.stem}-interactive-{kind}.sock'
    if len(str(preferred)) <= PORTABLE_SOCKET_PATH_MAX:  # fits on every OS (macOS is strictest)
        return preferred
    run_dir = QEMU_STATE_DIR / 'run'
    run_dir.mkdir(parents=True, exist_ok=True)
    fallback = run_dir / f'.interactive-{uuid.uuid4().hex[:8]}.{kind}'
    if len(str(fallback)) > PORTABLE_SOCKET_PATH_MAX:
        raise InteractiveSessionError(
            f'{kind.upper()} socket path too long ({len(str(fallback))} > {PORTABLE_SOCKET_PATH_MAX} chars): {fallback}'
        )
    return fallback


def build_post_install_qemu_cmd(
    disk_path: Path,
    nvram_path: Path | None,
    os_def: OsDefinition,
    ram_mb: int,
    cpus: int,
    qmp_sock_path: Path,
    qga_sock_path: Path | None = None,
    allow_emulation: bool = False,
    headless: bool = False,
    disk_bus: str | None = None,
    second_disk: Path | None = None,
) -> list[str]:
    """Build the QEMU argv that boots a *finished* disk (no ISO, no -no-reboot).

    Single definition shared by the interactive post-install session and recipe
    build-time provisioning. Both must boot a built disk *identically* — same boot
    mode, same NVMe-vs-virtio controller choice, same display device — or a disk
    that provisions cleanly could fail to boot interactively (or vice versa), and
    the difference would be invisible until someone hit it.

    Notably this does NOT apply the ``highmem-mmio/ecam/redists=off`` machine
    properties that ``windows_creator._run_qemu_install_phase`` needs on aarch64:
    those exist so edk2 can enumerate PCI/USB while running *Windows Setup*, and
    a booted Windows kernel does not need them. Verified on the real
    ``windows11arm64`` recipe disk — ``virtio-serial`` + ``virtserialport``
    enumerate on plain ``virt``, and the guest agent answered in ~3 s.

    Args:
        qga_sock_path: When given, adds the guest-agent virtio-serial channel.
        headless: Use ``-display none`` instead of a native window. Provisioning
            turns this on when it is not attached to a TTY (CI, background runs),
            where an unwatched window is pure overhead.
        disk_bus: How the disk is attached, see :func:`disk_helpers.disk_device_args`.
        second_disk: A raw disk to attach as virtio-blk.

    Returns:
        The full QEMU argv.
    """
    arch_params = qemu_params_for_arch(os_def, allow_emulation)

    cmd = [
        arch_params['exe'],
        '-machine',
        arch_params['machine'],
        '-cpu',
        arch_params['cpu'],
        '-m',
        str(ram_mb),
        '-smp',
        str(cpus),
    ]
    # Boot from installed disk — per-arch controller matching installation
    # (aarch64 NVMe / x86_64 virtio-blk) so Windows finds its boot driver.
    cmd += disk_device_args(disk_path, os_def, bootindex=0, bus=disk_bus)
    if second_disk is not None:
        cmd += ['-drive', f'file={second_disk},format=raw,if=none,id=hd1', '-device', 'virtio-blk-pci,drive=hd1']
    # QMP for ACPI shutdown
    cmd += ['-qmp', f'unix:{qmp_sock_path},server=on,wait=off']

    # QEMU guest agent channel (virtio-serial) for the console / provisioning.
    if qga_sock_path is not None:
        cmd += [
            '-chardev',
            f'socket,path={qga_sock_path},server=on,wait=off,id=qga0',
            '-device',
            'virtio-serial',
            '-device',
            'virtserialport,chardev=qga0,name=org.qemu.guest_agent.0',
        ]

    cmd += [
        # Network
        '-netdev',
        'user,id=net0',
        '-device',
        'virtio-net-pci,netdev=net0',
        # USB tablet/keyboard for native display
        '-device',
        'qemu-xhci',
        '-device',
        'usb-tablet',
        '-device',
        'usb-kbd',
        # Virtio RNG
        '-device',
        'virtio-rng-pci',
    ]

    # VGA / display device (architecture-specific)
    cmd.extend(arch_params['vga_args'])

    # Native display (platform-specific)
    if headless:
        cmd.extend(['-display', 'none'])
    elif platform.system() == 'Darwin':
        cmd.extend(['-display', 'cocoa'])
    else:
        cmd.extend(['-display', 'gtk'])

    # Add UEFI firmware if required
    needs_uefi = os_def.requires_uefi or os_def.architecture == 'aarch64'
    if needs_uefi and nvram_path is not None:
        ovmf_code, _ = find_ovmf_firmware(os_def.architecture)
        pflash_args = [
            '-drive',
            f'if=pflash,format=raw,readonly=on,file={ovmf_code}',
            '-drive',
            f'if=pflash,format=raw,file={nvram_path}',
        ]
        machine_idx = cmd.index('-machine') + 2
        cmd[machine_idx:machine_idx] = pflash_args

    return cmd


def run_post_install_session(
    disk_path: Path,
    nvram_path: Path | None,
    os_def: OsDefinition,
    ram_mb: int,
    cpus: int,
    console_mode: bool = False,
    ask_store: bool = False,
    allow_emulation: bool = False,
) -> tuple[bool, list[dict]]:
    """Boot a finished VM disk image for manual customization.

    Starts QEMU from the installed disk (no ISO, no kernel/initrd, no -no-reboot)
    so the user can install additional software on top of the automated setup.

    With ``console_mode`` (used by `env extend --interactive --console`) a QEMU
    guest-agent channel is added and an interactive console runs in the terminal
    alongside the GUI window, recording the commands the user runs. Without it a
    GUI-only press-Enter wait is used and no recording is produced.

    ``ask_store`` marks this as an extend session, where a store/discard decision
    is required. In the GUI-only branch (``console_mode`` False), once the VM is
    down the user is prompted *"Create the new environment from this session?"* on
    a TTY (non-TTY → discard). In ``console_mode`` the console already owns that
    decision. When ``ask_store`` is False (the `vm create` path) the store flag is
    irrelevant, the caller ignores the return value, and ``(True, [])`` is
    returned — behaviour unchanged.

    Args:
        disk_path: Path to the qcow2 disk image.
        nvram_path: Path to NVRAM file (None if UEFI is not required).
        os_def: OS definition for architecture-specific parameters.
        ram_mb: RAM allocation in MB.
        cpus: Number of CPU cores.
        console_mode: If True, attach the guest-agent console and record commands.
        ask_store: If True, prompt for a store/discard decision in the GUI-only
            branch (extend sessions); kept False for `vm create`.
        allow_emulation: Permit QEMU TCG software emulation when the guest
            architecture doesn't match the host (see --allow-emulation)

    Returns:
        Tuple of ``(store, recorded)``. In ``console_mode`` these are passed
        through from the console: ``store`` is the user's explicit decision to
        create the new environment, ``recorded`` the commands to fold in. In the
        GUI-only branch ``recorded`` is always ``[]`` and ``store`` is the
        prompted decision when ``ask_store`` (else ``True``).
    """
    # QMP socket for ACPI shutdown; QGA socket only when the console is used.
    qmp_sock_path = _interactive_socket(disk_path, 'qmp')
    qga_sock_path = _interactive_socket(disk_path, 'qga') if console_mode else None

    cmd = build_post_install_qemu_cmd(
        disk_path,
        nvram_path,
        os_def,
        ram_mb,
        cpus,
        qmp_sock_path=qmp_sock_path,
        qga_sock_path=qga_sock_path,
        allow_emulation=allow_emulation,
    )

    log.info(f'Starting interactive post-install session: {" ".join(cmd)}')

    process = start_qemu(cmd)

    # Check for early QEMU failure
    time.sleep(3)
    if process.poll() is not None:
        raise InteractiveSessionError(f'QEMU exited immediately (code {process.returncode}): {qemu_stderr(process)}')

    display_backend = 'Cocoa' if platform.system() == 'Darwin' else 'GTK'
    print_section('Interactive Post-Install Session')
    console.print(f'  A QEMU [bold]{display_backend}[/bold] window has opened.')
    if console_mode:
        console.print('  Use the window for GUI-only steps; use the console below to run commands.')
    else:
        console.print('  Install additional software or configure the VM as needed.')

    store = True
    recorded: list[dict] = []
    windows = 'windows' in (os_def.platform or '').lower()
    try:
        if console_mode:
            store, recorded = run_extend_console(qga_sock_path, qmp_sock_path, process, windows=windows)
        else:
            wait_for_input_or_exit(process, qmp_sock_path)
            if ask_store:
                # Extend session, GUI-only: the VM is down; ask whether to keep
                # the result. Non-TTY is ambiguous → discard (matches console).
                if sys.stdin.isatty():
                    store = _confirm(
                        'Create the new environment from this session?',
                        default_yes=True,
                    )
                else:
                    store = False
    finally:
        for sock in (qmp_sock_path, qga_sock_path):
            if sock is not None and sock.exists():
                sock.unlink()

    if process.returncode and process.returncode != 0:
        raise InteractiveSessionError(f'QEMU exited with code {process.returncode}: {qemu_stderr(process)}')

    print_step('[green]Interactive session completed.[/green]')
    return store, recorded
