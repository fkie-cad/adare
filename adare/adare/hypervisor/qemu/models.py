"""
QEMU-specific data models.

Extends base hypervisor models with QEMU-specific format conversion.
"""

import logging
from dataclasses import dataclass, field
from typing import Any

from adare.config import DEFAULT_RESOLUTION_WH
from adare.hypervisor.base.models import CommandResult as BaseCommandResult
from adare.hypervisor.base.models import PortForwardingRule as BasePortForwardingRule
from adare.hypervisor.base.models import SharedFolderConfig as BaseSharedFolderConfig

log = logging.getLogger(__name__)


@dataclass
class PortForwardingRule(BasePortForwardingRule):
    """QEMU port forwarding rule."""


# SharedFolderConfig and CommandResult can use base implementations directly
# Re-export them for backward compatibility
SharedFolderConfig = BaseSharedFolderConfig
CommandResult = BaseCommandResult


@dataclass
class QEMUVMConfig:
    """
    QEMU VM configuration stored in JSON format.

    This configuration is saved to a JSON file for each VM to persist its settings.
    """

    vm_name: str
    uuid: str
    guest_os: str
    disk_path: str
    architecture: str = 'x86_64'  # 'x86_64' or 'aarch64'
    cpus: int = 2
    ram: int = 2048  # MB
    machine: str = 'pc'
    accel: str = 'kvm'
    drive_format: str = 'qcow2'
    disk_bus: str | None = None  # 'virtio' if a Windows ARM disk boots from it; None: the usual one
    boot_mode: str = 'bios'  # 'bios' or 'uefi'
    network: str = 'user'
    port_forwarding_rules: dict[str, dict[str, Any]] = None  # Serialized port forwarding rules
    qmp_socket_path: str = ""  # Path to QMP monitor socket
    guest_agent_socket_path: str = ""  # Path to guest agent socket
    pid_file_path: str = ""  # Path to PID file for running VM
    is_external: bool = False  # True if disk is external (--no-copy mode)

    # Display configuration (for libvirt integration)
    display_enabled: bool = False  # False = headless (virt-manager can still connect via VNC)
    vnc_port: int | None = None  # None = autoport, or specify explicit port
    libvirt_domain_name: str | None = None  # Track libvirt domain name

    # Guest display resolution — drives virtio-gpu xres/yres (+ EDID) so the guest
    # advertises this mode instead of the QEMU device defaults (1280x800).
    resolution_x: int = DEFAULT_RESOLUTION_WH[0]
    resolution_y: int = DEFAULT_RESOLUTION_WH[1]

    # VM logging configuration (for experiment runs)
    serial_console_log_path: str | None = None  # Path to serial console log
    qemu_debug_log_path: str | None = None  # Path to QEMU debug log

    # virtio-fs shared directory configuration
    # When enabled, uses virtio-fs instead of libguestfs for file transfer
    virtiofs_enabled: bool = True  # Default to virtio-fs mode
    virtiofs_shares: list[dict[str, Any]] = field(default_factory=list)  # List of share configs

    # SMB share path — ephemeral temp dir for QEMU SLIRP SMB sharing (macOS)
    smb_share_path: str | None = None

    # Live-installer boot configuration (GUI-automated / manual installs)
    # When set, an installer ISO is attached as a CDROM device.
    iso_path: str = ''  # Path to installer ISO to attach as a CDROM (empty = none)
    boot_from_cdrom: bool = False  # True = boot the CDROM first (order 1), disk second

    # pcap capture: netdev id -> pcap file path (see hypervisor.qemu.pcap_capture).
    # Only 'net0' (the outside-world SLIRP netdev) is populated today; a future
    # per-segment netdev is just another key in this same dict.
    pcap_paths: dict[str, str] = field(default_factory=dict)

    # Multi-machine experiments: name of an isolated libvirt <network> this VM
    # attaches a second NIC to, so it can reach sibling VMs of the same run
    # (see hypervisor.qemu.libvirt_network). None = single NIC, unchanged.
    secondary_network_name: str | None = None

    # QEMU guest-agent virtio-serial channel. The host-side (agent-free) backend turns it
    # off so that the guest's qemu-guest-agent has no port to attach to and does not run.
    guest_agent_channel: bool = True

    def __post_init__(self):
        """Initialize empty collections if None."""
        if self.port_forwarding_rules is None:
            self.port_forwarding_rules = {}
        # Defensive: ensure virtiofs_shares is never None even if set externally
        if self.virtiofs_shares is None:
            self.virtiofs_shares = []
        if self.pcap_paths is None:
            self.pcap_paths = {}

    def to_dict(self) -> dict[str, Any]:
        """Convert config to dictionary for JSON serialization."""
        return {
            'vm_name': self.vm_name,
            'uuid': self.uuid,
            'guest_os': self.guest_os,
            'disk_path': self.disk_path,
            'architecture': self.architecture,
            'cpus': self.cpus,
            'ram': self.ram,
            'machine': self.machine,
            'accel': self.accel,
            'drive_format': self.drive_format,
            'disk_bus': self.disk_bus,
            'boot_mode': self.boot_mode,
            'network': self.network,
            'port_forwarding_rules': self.port_forwarding_rules,
            'qmp_socket_path': self.qmp_socket_path,
            'guest_agent_socket_path': self.guest_agent_socket_path,
            'pid_file_path': self.pid_file_path,
            'is_external': self.is_external,
            'display_enabled': self.display_enabled,
            'vnc_port': self.vnc_port,
            'libvirt_domain_name': self.libvirt_domain_name,
            'resolution_x': self.resolution_x,
            'resolution_y': self.resolution_y,
            'serial_console_log_path': self.serial_console_log_path,
            'qemu_debug_log_path': self.qemu_debug_log_path,
            'virtiofs_enabled': self.virtiofs_enabled,
            'virtiofs_shares': self.virtiofs_shares,
            'smb_share_path': self.smb_share_path,
            'iso_path': self.iso_path,
            'boot_from_cdrom': self.boot_from_cdrom,
            'pcap_paths': self.pcap_paths,
            'guest_agent_channel': self.guest_agent_channel,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'QEMUVMConfig':
        """Create config from dictionary (JSON deserialization).

        Provides backward compatibility for VMs created before libvirt integration
        and for migration from single virtiofs_shared_dir to multiple shares.
        """
        # Provide defaults for new fields if missing (backward compatibility)
        data.setdefault('display_enabled', False)
        data.setdefault('vnc_port', None)
        data.setdefault('libvirt_domain_name', None)
        data.setdefault('resolution_x', DEFAULT_RESOLUTION_WH[0])
        data.setdefault('resolution_y', DEFAULT_RESOLUTION_WH[1])
        data.setdefault('serial_console_log_path', None)
        data.setdefault('qemu_debug_log_path', None)
        data.setdefault('boot_mode', 'bios')
        data.setdefault('architecture', 'x86_64')

        # virtio-fs defaults and backward compatibility
        data.setdefault('virtiofs_enabled', True)

        # Migrate old single-directory format to new multi-share format
        if 'virtiofs_shared_dir' in data:
            old_path = data.pop('virtiofs_shared_dir')
            if old_path and 'virtiofs_shares' not in data:
                # Convert old single-share to new list format
                data['virtiofs_shares'] = [
                    {'tag': 'adare', 'host_path': old_path, 'guest_mount': '/adare', 'readonly': False}
                ]
                log.debug("Migrated old virtiofs_shared_dir to virtiofs_shares list")

        data.setdefault('virtiofs_shares', [])
        data.setdefault('smb_share_path', None)

        # Live-installer boot defaults (backward compatibility)
        data.setdefault('iso_path', '')
        data.setdefault('boot_from_cdrom', False)
        data.setdefault('pcap_paths', {})
        data.setdefault('guest_agent_channel', True)
        return cls(**data)
