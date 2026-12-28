"""Windows ARM images are moved to a virtio disk, and everything that runs them knows it."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from adare.backend.vm import image_record
from adare.hypervisor.exceptions import HypervisorException
from adare.hypervisor.qemu.vm_creator.disk_helpers import disk_device_args
from adare.hypervisor.qemu.vm_creator.guest_readiness import (
    AUTOLOGIN_WINDOWS,
    REBOOT_WINDOWS,
    GuestNotReadyError,
    make_guest_ready,
)
from adare.hypervisor.qemu.vm_creator.os_catalog import SetupLevel, get_os_definition
from adare.hypervisor.qemu.vm_creator.windows_graphics_driver import use_official_driver
from adare.hypervisor.qemu.vm_creator.windows_virtio_disk import LOAD_DRIVER_AT_BOOT

pytestmark = pytest.mark.unit

RUN_PROVISION = 'adare.hypervisor.qemu.vm_creator.provision_creator.run_provision'
ARM = get_os_definition('windows11arm64')


class Provisions:
    """run_provision, which fails in the passes where ``fails(options)`` is true."""

    def __init__(self, fails=lambda options: False):
        self.passes, self.fails = [], fails

    def __call__(self, base_disk, dest_disk, commands, **options):
        self.passes.append((base_disk.name, commands, options))
        if second := options.get('second_disk'):
            assert second.stat().st_size == 64 * 1024 * 1024
        if self.fails(options):
            raise HypervisorException('no boot device')
        dest_disk.write_text(f'{base_disk.read_text()} {options.get("disk_bus")}')
        return dest_disk


@pytest.fixture
def disk(tmp_path):
    path = tmp_path / 'win.qcow2'
    path.write_text('installed')
    return path


def _ready(disk, provisions, os_def=ARM):
    with patch(RUN_PROVISION, provisions):
        return make_guest_ready(disk, os_def, SetupLevel.BASE, 8192, 4)


def test_the_checks_run_from_the_virtio_disk(disk):
    provisions = Provisions()
    assert _ready(disk, provisions) == disk
    (first, driver, options), (second, checks, checked) = provisions.passes
    assert (first, driver, options['flatten']) == ('win.qcow2', [LOAD_DRIVER_AT_BOOT], False)
    assert (options['after_commands'], checked.get('after_commands')) == (use_official_driver, None)
    assert (second, checks, checked['disk_bus']) == ('win.virtio.qcow2', [REBOOT_WINDOWS, AUTOLOGIN_WINDOWS], 'virtio')
    assert disk.read_text() == 'installed None virtio'
    assert image_record.noted_disk_bus(disk) == 'virtio'
    assert {path.name for path in disk.parent.iterdir()} == {'win.qcow2', 'win.disk-bus.txt'}


@pytest.mark.parametrize('failing', ['second_disk', 'disk_bus'])
def test_windows_that_does_not_take_the_disk_stays_on_nvme(disk, failing):
    image_record.note_disk_bus(disk, 'virtio')  # of an image that was here before
    provisions = Provisions(lambda options: bool(options.get(failing)))
    _ready(disk, provisions)
    assert provisions.passes[-1][2].get('disk_bus') is None
    assert provisions.passes[-1][2]['after_commands'] is use_official_driver
    assert disk.read_text() == 'installed None'
    assert image_record.noted_disk_bus(disk) is None
    assert {path.name for path in disk.parent.iterdir()} == {'win.qcow2'}


def test_a_disk_that_boots_neither_way_is_an_error(disk):
    with pytest.raises(GuestNotReadyError):
        _ready(disk, Provisions(lambda options: True))
    assert disk.read_text() == 'installed'


@pytest.mark.parametrize('name', ['windows11', 'ubuntu2404arm64'])
def test_other_systems_take_one_pass(disk, name):
    provisions = Provisions()
    _ready(disk, provisions, get_os_definition(name))
    assert len(provisions.passes) == 1
    assert provisions.passes[0][2]['after_commands'] is not use_official_driver


def test_the_disk_model_follows_the_bus():
    models = [disk_device_args(Path('d.qcow2'), ARM, bus=bus)[-1].split(',')[0] for bus in (None, 'virtio')]
    assert models == ['nvme', 'virtio-blk-pci']


def test_the_record_and_the_note_name_the_bus(disk):
    def record():
        return image_record.new_record(disk=disk, sha256='a' * 64, hypervisor='qemu', os_block={}, build=None)

    assert 'disk_bus' not in record()
    assert image_record.disk_bus(None, disk) is None
    image_record.note_disk_bus(disk, 'virtio')
    assert record()['disk_bus'] == 'virtio'
    assert image_record.disk_bus(None, disk) == 'virtio'
    assert image_record.disk_bus(json.dumps(record()), disk.with_name('elsewhere.qcow2')) == 'virtio'
