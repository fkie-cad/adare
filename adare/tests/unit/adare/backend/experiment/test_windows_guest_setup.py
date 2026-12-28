"""What a Windows guest is told to do before a run: found with a real Windows 11 VM."""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from adare.backend.experiment import agent_lifecycle
from adare.backend.experiment.agent_command_builders import (
    EnvironmentInfo,
    LinuxAgentCommandBuilder,
    WindowsAgentCommandBuilder,
    _windows_install,
)
from adare.hypervisor.qemu.file_transfer.smb_strategy import SMBStrategy

pytestmark = pytest.mark.unit


class Guest:
    vm_name = 'win'

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def run_command(self, command, **options):
        self.calls.append((command, options))
        code = self.answers.pop(0) if self.answers else 0
        return SimpleNamespace(returncode=code, stdout='', stderr='busy' if code else '')


@pytest.fixture
def waits(monkeypatch):
    seen = []

    async def sleep(seconds):
        seen.append(seconds)

    monkeypatch.setattr(agent_lifecycle.asyncio, 'sleep', sleep)
    return seen


def test_an_install_that_fails_is_not_hidden_by_the_second_pass():
    steps = _windows_install('pip install', 'a.whl b.whl').split('; ')
    assert steps[1:] == [
        'pip install a.whl b.whl',
        'if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }',
        'pip install --force-reinstall --no-deps a.whl b.whl',
    ]


def test_pyyaml_is_built_without_a_compiler():
    assert _windows_install('pip install', 'a.whl').startswith("$env:PYYAML_FORCE_LIBYAML = '0'; ")


def _set_screen(guest):
    asyncio.run(agent_lifecycle._run_in_console_session(guest, 'resize', threading.Event(), 'Setting the resolution'))


def test_a_busy_guest_gets_its_resolution_later(waits):
    guest = Guest(-1, -1, 0)
    _set_screen(guest)
    assert (len(guest.calls), len(waits)) == (3, 2)
    assert guest.calls[0][1]['run_as_user'] and guest.calls[0][1]['admin']


def test_a_resolution_that_cannot_be_set_does_not_end_the_run(waits, caplog):
    _set_screen(Guest(1))
    assert 'Setting the resolution failed, the screen of this run may differ' in caplog.text


def test_the_config_for_the_agent_has_no_byte_order_mark(monkeypatch):
    """Set-Content of a guest can write one, and the agent then ran without its token and tools."""
    guest = Guest()

    async def sleep(_seconds):
        pass

    monkeypatch.setattr('adare.hypervisor.qemu.file_transfer.smb_strategy.asyncio.sleep', sleep)
    context = SimpleNamespace(vm=guest, guest_platform='windows', user_interrupt_event=threading.Event())
    asyncio.run(SMBStrategy()._mount_smb_windows(context))
    written = next(command for command, _ in guest.calls if 'config.json' in command)
    assert '[IO.File]::WriteAllText($cfgPath' in written
    assert 'Set-Content' not in written


@pytest.mark.parametrize('builder', [WindowsAgentCommandBuilder, LinuxAgentCommandBuilder])
def test_the_settings_a_qemu_guest_got_with_its_files_are_not_overwritten(builder):
    """A second copy lost the local tool paths of the SMB mount and began with a byte-order mark."""

    def setup(hypervisor):
        commands = builder(Path('/nowhere'), {}, 18765, hypervisor_type=hypervisor).build_setup_commands
        return [step.command for step in asyncio.run(commands(EnvironmentInfo(False, False, None, 'windows'), Guest()))]

    assert not any('config.json' in command for command in setup('qemu'))
    writers = [command for command in setup('virtualbox') if 'config.json' in command]
    assert len(writers) == 1
    assert 'Set-Content' not in writers[0]
