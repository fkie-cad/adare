"""Windows on ARM starts reliably: no device that the image does not know, no crash, one screen.

Every run starts a fresh copy of the image, so Windows sets up each device that is new to it during that
start. With the graphics driver of the UTM guest tools a second new device crashed Windows: first the memory
balloon, later the network card in another place. The first test finds such a device without a VM. The live
test starts Windows several times. Run it after a change to the devices or the graphics driver of an image::

    ADARE_WINDOWS_ARM_IMAGE=/path/to/windows11arm64.qcow2 pytest tests/unit -m live_vm -k windows_arm
"""

import json
import os
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET
from base64 import b64decode, b64encode
from pathlib import Path

import pytest

from adare.hypervisor.qemu.accel import native_accel
from adare.hypervisor.qemu.libvirt_undefine import delete_firmware_state_flags, undefine
from adare.hypervisor.qemu.libvirt_xml import generate_domain_xml
from adare.hypervisor.qemu.models import QEMUVMConfig

IMAGE = os.environ.get('ADARE_WINDOWS_ARM_IMAGE', '')
STARTS = int(os.environ.get('ADARE_WINDOWS_ARM_STARTS', '5'))
START_TIMEOUT = 180

# The ways ADARE gives a run its network: none of its own (host-side backend), a shared folder, forwarded ports.
NETWORKS = {
    'plain': {},
    'share': {'smb_share_path': '/tmp'},
    'ports': {'port_forwarding_rules': {'agent': {'protocol': 'tcp', 'host_port': 0, 'guest_port': 18765}}},
}
# What Windows may find. All but the graphics card are known from the image build.
KNOWN_DEVICES = {
    'controller pci',
    'controller usb',
    'controller virtio-serial',
    'input keyboard',
    'input tablet',
    'nvme pcie.0 0x1e',
    'virtio-gpu-pci pcie.0 0x1d',
    'virtio-keyboard-device',
    'virtio-net-pci pcie.0 0x1f',
}
# Linux hosts have always added a mouse, also while the image is built.
HOST_DEVICES = {'Darwin': set(), 'Linux': {'input mouse'}}
# channel and console sit on virtio-serial; the TPM is no PCI device, and only hosts with swtpm have it
NOT_A_DEVICE = {'emulator', 'channel', 'console', 'graphics', 'tpm'}


def domain_xml(network: str, **settings) -> str:
    settings = {'disk_path': '/tmp/disk.qcow2', 'vm_name': 'adare-arm-start-test', 'uuid': str(uuid.uuid4())} | settings
    config = QEMUVMConfig(
        guest_os='windows11',
        architecture='aarch64',
        machine='virt',
        accel=native_accel(),
        boot_mode='uefi',
        **NETWORKS[network],
        **settings,
    )
    return generate_domain_xml(config)


def devices(xml: str) -> set[str]:
    """Each device as its kind and, where one is set, its place."""
    root = ET.fromstring(xml)
    found = set()
    for element in root.find('devices'):
        model = element.find('model')
        if element.tag in NOT_A_DEVICE or 'none' in (element.get('model'), model is not None and model.get('type')):
            continue
        address = element.find('address')
        if element.tag == 'interface':
            place = f'pcie.{address.get("bus")} {address.get("slot")}' if address is not None else 'chosen by libvirt'
            found.add(f'virtio-net-pci {place}')
        else:
            found.add(' '.join(filter(None, (element.tag, element.get('type') or element.get('model')))))
    arguments = [element.get('value') for element in root.iter() if element.tag.endswith('}arg')]
    for option, value in zip(arguments, arguments[1:], strict=False):
        if option == '-device':
            name, *settings = value.split(',')
            place = dict(setting.split('=', 1) for setting in settings)
            found.add(' '.join(filter(None, (name, place.get('bus'), place.get('addr')))))
    return found


@pytest.mark.unit
@pytest.mark.parametrize('host', HOST_DEVICES)
@pytest.mark.parametrize('network', NETWORKS)
def test_a_run_adds_no_device_that_is_new_to_windows_arm(network, host, monkeypatch):
    monkeypatch.setattr('platform.system', lambda: host)
    builder = 'adare.hypervisor.qemu.libvirt_xml_builder'
    monkeypatch.setattr(f'{builder}.find_ovmf_firmware', lambda *_: ('/tmp/code.fd', '/tmp/vars.fd'))
    monkeypatch.setattr(f'{builder}.create_nvram_for_vm', lambda *_: '/tmp/nvram.fd')
    unknown = devices(domain_xml(network)) ^ (KNOWN_DEVICES | HOST_DEVICES[host])
    assert not unknown, 'Windows on ARM can crash when it sets up a new device: run the live test in this file'


# --- With a real Windows ---

ASK_WINDOWS = r"""
$ProgressPreference = 'SilentlyContinue'
$screens = Get-ChildItem HKLM:\SYSTEM\CurrentControlSet\Control\GraphicsDrivers\Configuration |
    Sort-Object { $_.GetValue('Timestamp') } | Select-Object -Last 1
$card = Get-PnpDevice -Class Display -PresentOnly
@{ screens = @(Get-ChildItem $screens.PSPath).Count
   cards = @($card | ForEach-Object { "$($_.Status)" })
   crashes = @(Get-ChildItem C:\Windows\Minidump, C:\Windows\MEMORY.DMP -ErrorAction SilentlyContinue).Count
} | ConvertTo-Json -Compress
"""


class Windows:
    """One start of a fresh copy of the image. A restart powers it off, so a crash is not missed."""

    def __init__(self, folder: Path, network: str):
        import libvirt

        from adare.backend.vm.image_record import noted_disk_bus
        from adare.config import HYPERVISOR_CONFIGS

        disk = folder / 'start-overlay-.qcow2'
        create = ['create', '-q', '-f', 'qcow2', '-b', IMAGE, '-F', 'qcow2', str(disk)]
        subprocess.run([HYPERVISOR_CONFIGS['qemu']['qemu_img_exe'], *create], check=True)
        xml = domain_xml(
            network,
            vm_name=f'adare-arm-start-{uuid.uuid4().hex[:8]}',
            disk_path=str(disk),
            disk_bus=noted_disk_bus(Path(IMAGE)),
            cpus=4,
            ram=8192,
            qmp_socket_path=f'/tmp/{uuid.uuid4().hex[:8]}.qmp',
            guest_agent_socket_path=f'/tmp/{uuid.uuid4().hex[:8]}.qga',
        )
        restart = '<on_reboot>restart</on_reboot>'
        assert restart in xml
        self._connection = libvirt.open(HYPERVISOR_CONFIGS['qemu'].get('libvirt_uri', 'qemu:///session'))
        self.domain = self._connection.defineXML(xml.replace(restart, '<on_reboot>destroy</on_reboot>'))

    def __enter__(self):
        self.domain.create()
        return self

    def __exit__(self, *_):
        if self.domain.isActive():
            self.domain.destroy()
        undefine(self.domain, delete_firmware_state_flags())
        self._connection.close()

    def _agent(self, command: str, **arguments):
        import libvirt_qemu

        message = json.dumps({'execute': command, 'arguments': arguments})
        return json.loads(libvirt_qemu.qemuAgentCommand(self.domain, message, 5, 0))['return']

    def answer(self) -> dict:
        """What Windows says about itself, as soon as it is up."""
        import libvirt

        script = b64encode(ASK_WINDOWS.encode('utf-16le')).decode()
        process = None
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            assert self.domain.isActive(), 'Windows restarted while it started: it crashed'
            try:
                if process is None:
                    arguments = {'path': 'powershell.exe', 'arg': ['-NoProfile', '-EncodedCommand', script]}
                    process = self._agent('guest-exec', **arguments, **{'capture-output': True})['pid']
                status = self._agent('guest-exec-status', pid=process)
                if status['exited']:
                    return json.loads(b64decode(status['out-data']))
            except libvirt.libvirtError:
                pass  # the guest agent is not up yet
            time.sleep(1)
        pytest.fail(f'Windows did not answer within {START_TIMEOUT} s')


@pytest.mark.slow
@pytest.mark.live_vm
@pytest.mark.skipif(not IMAGE, reason='set ADARE_WINDOWS_ARM_IMAGE to a Windows ARM image')
@pytest.mark.parametrize('start', range(STARTS))
@pytest.mark.parametrize('network', ['plain', 'share'])
def test_windows_arm_starts_with_one_screen(tmp_path, network, start):
    """The crash does not happen in every start, so one good start proves little."""
    with Windows(tmp_path, network) as windows:
        assert windows.answer() == {'screens': 1, 'cards': ['OK'], 'crashes': 0}
