"""External snapshots: the virsh / qemu-img calls, their order, and what a failure leaves behind."""

import base64
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from adare.hypervisor.qemu.mixins import snapshots

pytestmark = pytest.mark.unit

libvirt = pytest.importorskip('libvirt')

MODELLED_DISK = ' Type   Device   Target   Source\n---\n file   disk     vda      /disks/run.qcow2\n'
DOMAIN_XML = (
    '<domain><name>run-1</name><devices>'
    "<filesystem type='mount'><driver type='virtiofs'/></filesystem><disk/>"
    '</devices></domain>'
)


@pytest.fixture
def snap(qemu_vm, run_recorder, monkeypatch, tmp_path):
    """A running VM whose disk libvirt models; ``snap.virsh()`` lists the virsh / virt-xml calls."""
    clock = [0.0]
    monkeypatch.setattr(snapshots.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(snapshots.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr('adare.hypervisor.qemu.guest_clock.resync_guest_clock', lambda vm: True)

    def create_overlay(argv):
        Path(argv[-1]).write_bytes(b'fresh')
        return 0, '', ''

    run_recorder.replies.update(
        {
            'domblklist': (0, MODELLED_DISK, ''),
            'dumpxml': (0, DOMAIN_XML, ''),
            'info': (0, json.dumps({'backing-filename': '/base.qcow2', 'backing-filename-format': 'qcow2'}), ''),
            'create': create_overlay,
        }
    )
    qemu_vm.memory = tmp_path / 'snapshots' / 'one.save'
    qemu_vm.disk = tmp_path / 'snapshots' / 'one.qcow2'
    qemu_vm.run = run_recorder
    return qemu_vm


def _calls(vm, *programs):
    return [argv for argv in vm.run.argvs if argv[0] in programs]


@pytest.mark.parametrize('uri', ['qemu:///session', 'qemu:///system'])
class TestConnection:
    """virsh / virt-xml talk to the libvirt ADARE defined the domain in, not to their own default."""

    @pytest.fixture(autouse=True)
    def _uri(self, uri, monkeypatch):
        from adare.config import HYPERVISOR_CONFIGS

        monkeypatch.setitem(HYPERVISOR_CONFIGS, 'qemu', {**HYPERVISOR_CONFIGS.get('qemu', {}), 'libvirt_uri': uri})

    def test_every_call_of_a_create_and_restore(self, snap, uri):
        assert snap.create_external_snapshot('one', str(snap.memory), str(snap.disk))
        snap.memory.write_bytes(b'ram')
        snap.disk.write_bytes(b'dirty')
        assert snap.restore_external_snapshot(str(snap.memory), str(snap.disk))
        assert snap._check_guest_agent()

        virsh = _calls(snap, 'virsh')
        assert {argv[3] for argv in virsh} == {
            'domblklist',
            'qemu-agent-command',
            'snapshot-create',
            'destroy',
            'dumpxml',
            'restore',
        }
        assert all(argv[:3] == ['virsh', '-c', uri] for argv in virsh)
        (virt_xml,) = _calls(snap, 'virt-xml')
        assert virt_xml[:4] == ['virt-xml', '--connect', uri, 'run-1']


class TestCreate:
    def _create(self, snap, name='one'):
        return snap.create_external_snapshot(name, str(snap.memory), str(snap.disk))

    def test_the_vm_is_paused_for_the_snapshot_and_resumed(self, snap):
        during = []
        snap.run.replies['snapshot-create'] = lambda argv: during.append(snap.get_state()) or (0, '', '')
        assert self._create(snap) is True
        assert during == ['paused']
        assert snap.fake_domain.calls == ['suspend', 'resume']
        (create,) = [argv for argv in snap.run.argvs if 'snapshot-create' in argv]
        assert create[-3:] == ['--live', '--atomic', '--no-metadata']

    def test_names_and_paths_are_escaped_in_the_xml(self, snap, tmp_path):
        seen = []

        def read_xml(argv):
            (path,) = [word for word in argv if word.endswith('.xml')]
            seen.append(Path(path).read_text())
            return 0, '', ''

        snap.memory = tmp_path / "it's <R&D>" / 'one.save'
        snap.disk = tmp_path / "it's <R&D>" / 'one.qcow2'
        snap.run.replies['snapshot-create'] = read_xml
        assert self._create(snap, name="before <b> & 'c'") is True
        root = ET.fromstring(seen[0])
        assert root.tag == 'domainsnapshot'
        assert root.findtext('name') == "before <b> & 'c'"
        assert root.find('memory').attrib == {'snapshot': 'external', 'file': str(snap.memory)}
        assert root.find('disks/disk').attrib == {'name': 'vda', 'snapshot': 'external'}
        assert root.find('disks/disk/source').get('file') == str(snap.disk)

    def test_a_failed_snapshot_resumes_the_vm(self, snap):
        snap.run.replies['snapshot-create'] = (1, '', 'no space')
        assert self._create(snap) is False
        assert snap.get_state() == 'running'

    def test_a_vm_that_stays_paused_is_not_a_success(self, snap):
        snap.fake_domain.errors['resume'] = libvirt.libvirtError('cannot resume')
        assert self._create(snap) is False

    def test_a_stopped_vm(self, snap):
        snap.fake_domain.current = libvirt.VIR_DOMAIN_SHUTOFF
        assert self._create(snap) is False


class TestRestore:
    @pytest.fixture(autouse=True)
    def _files(self, snap):
        snap.memory.parent.mkdir()
        snap.memory.write_bytes(b'ram')
        snap.disk.write_bytes(b'dirty')

        def restored(argv):
            snap.fake_domain.current = libvirt.VIR_DOMAIN_PAUSED  # snapshots are taken paused
            return 0, '', ''

        snap.run.replies['restore'] = restored

    def _restore(self, snap):
        return snap.restore_external_snapshot(str(snap.memory), str(snap.disk))

    def test_the_overlay_is_reset_and_the_vm_resumed(self, snap):
        assert self._restore(snap) is True
        assert snap.disk.read_bytes() == b'fresh'
        assert snap.fake_domain.calls[-1] == 'resume'
        (create,) = [argv for argv in snap.run.argvs if argv[:2] == ['qemu-img', 'create']]
        assert create[2:8] == ['-f', 'qcow2', '-b', '/base.qcow2', '-F', 'qcow2']
        order = [w for argv in snap.run.argvs for w in argv if re.fullmatch('destroy|create|--edit|dumpxml|restore', w)]
        assert order == ['destroy', 'create', '--edit', 'dumpxml', 'restore']

    @pytest.mark.parametrize('failure', ['create', 'info', 'no backing file'])
    def test_a_failed_reset_keeps_the_old_overlay(self, snap, failure):
        """Without its overlay the checkpoint could never be restored again."""

        def half_written(argv):
            Path(argv[-1]).write_bytes(b'half')
            return 1, '', 'no space left on device'

        if failure == 'no backing file':
            snap.run.replies['info'] = (0, '{}', '')
        else:
            snap.run.replies[failure] = half_written if failure == 'create' else (1, '', 'broken')
        assert self._restore(snap) is False
        assert snap.disk.read_bytes() == b'dirty'
        assert sorted(p.name for p in snap.disk.parent.iterdir()) == ['one.qcow2', 'one.save']

    def test_a_vm_that_cannot_be_resumed_is_not_restored(self, snap):
        snap.fake_domain.errors['resume'] = libvirt.libvirtError('cannot resume')
        assert self._restore(snap) is False

    def test_a_failed_memory_restore(self, snap):
        snap.run.replies['restore'] = (1, '', 'bad file')
        assert self._restore(snap) is False

    def test_the_discovered_guest_path_survives(self, snap):
        """Nothing discovers it again after a restore, and it is the same guest."""
        snap._cached_guest_path = '/home/adare/.local/bin:/usr/bin'
        assert self._restore(snap) is True
        assert snap._cached_guest_path == '/home/adare/.local/bin:/usr/bin'
        assert snap._path_discovery_attempted is True

    def test_missing_files(self, snap):
        snap.disk.unlink()
        assert self._restore(snap) is False
        assert _calls(snap, 'qemu-img') == []


def test_remounting_in_the_user_session_keeps_quotes(make_qemu_vm, run_recorder):
    """The command travels cmd.exe -> PowerShell -> a script file written by a string literal."""
    vm = make_qemu_vm('windows11')
    vm.password = "pa'ss"
    vm._run_as_user_windows_sync("& 'C:\\a b\\virtiofs.exe' -t adare")
    (argv,) = run_recorder.argvs
    encoded = json.loads(argv[-1])['arguments']['arg'][-1].split()[-1]
    script = base64.b64decode(encoded).decode('utf-16le')
    assert "$p = 'pa''ss'" in script
    assert "'& ''C:\\a b\\virtiofs.exe'' -t adare' | Out-File" in script
