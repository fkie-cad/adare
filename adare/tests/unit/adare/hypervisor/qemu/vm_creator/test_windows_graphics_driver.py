"""New Windows ARM images get the official graphics driver; without it they still work."""

from pathlib import Path
from unittest.mock import patch

import pytest

from adare.hypervisor.qemu.vm_creator import windows_graphics_driver as driver
from adare.hypervisor.qemu.vm_creator.iso_utils import ISOExtractionError
from adare.hypervisor.qemu.vm_creator.qga_utils import QgaError

pytestmark = pytest.mark.unit

FILES = {'viogpudo.inf': b'inf', 'viogpudo.sys': b'sys', 'viogpudo.cat': b'cat'}


@pytest.fixture
def guest():
    """Records what reaches the guest; ``answers`` are the results of its commands."""
    module = driver.__name__
    with (
        patch(f'{module}.qga_push_file') as push,
        patch(f'{module}.qga_exec') as execute,
        patch(f'{module}.extract_virtio_driver', return_value=FILES) as extract,
        patch('adare.hypervisor.qemu.vm_creator.windows_creator._ensure_virtio_win_iso', return_value=Path('v.iso')),
    ):
        execute.return_value = (0, '', '')
        yield push, execute, extract


def test_the_driver_is_copied_and_then_swapped(guest):
    push, execute, extract = guest
    driver.use_official_driver(Path('qga'))
    extract.assert_called_once_with(Path('v.iso'), 'viogpudo/w11/ARM64')
    assert [call.args[2].rsplit('\\', 1)[1] for call in push.call_args_list] == list(FILES)
    script = execute.call_args_list[-1].args[1]
    assert script.index('/add-driver') < script.index('exit 1') < script.index('/delete-driver')


@pytest.mark.parametrize('failure', ['iso', 'copy', 'install'])
def test_a_failure_keeps_the_image(guest, failure, caplog):
    push, execute, extract = guest
    if failure == 'iso':
        extract.side_effect = ISOExtractionError('v.iso', 'not found')
    elif failure == 'copy':
        push.side_effect = QgaError('no reply')
    else:
        execute.side_effect = [(0, '', ''), (1, 'Failed to add driver package', '')]
    driver.use_official_driver(Path('qga'))
    assert "keeps UTM's graphics driver" in caplog.text
