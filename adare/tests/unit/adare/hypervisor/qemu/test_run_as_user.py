"""Windows commands in the user's session (``run_as_user``): the scheduled-task script, run by a real PowerShell.

``schtasks``, ``netstat`` and ``Start-Sleep`` are stand-ins playing back a sequence of task states;
everything else is the script a guest gets. What only a Windows guest can show (the real task
scheduler, a real session) is not covered here.
"""

import base64
import json
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

AGENT_LOGS = {
    'redirect_stdout': r'C:\Windows\Temp\adarevm_stdout.log',
    'redirect_stderr': r'C:\Windows\Temp\adarevm_stderr.log',
}
NOT_RUN_YET = ('Ready', '267011')
RUNNING = ('Running', '267009')

STUBS = r"""
$global:states = @('@STATES@' | ConvertFrom-Json)
$global:portAt = @PORT_AT@
$global:queries = 0; $global:slept = 0.0; $global:ports = 0
function schtasks {
    if ($args[0] -eq '/Create') { $global:create = $args; Copy-Item $script '@KEPT@' }
    if ($args[0] -eq '/Query') {
        $state = $global:states[[Math]::Min($global:queries, $global:states.Count - 1)].Split('|')
        $global:queries++
        '"TaskName","Status","Last Result"'
        '"\t","' + $state[0] + '","' + $state[1] + '"'
    }
}
function netstat {
    $global:ports++
    if ($global:portAt -ge 0 -and $global:queries -gt $global:portAt) { '  TCP  0.0.0.0:18765  0.0.0.0:0  LISTENING  42' }
}
function Start-Sleep { param($Seconds, $Milliseconds) $global:slept += $Seconds + $Milliseconds / 1000 }
"""


def _script(vm, command, **options) -> str:
    encoded = vm._build_guest_command_args(command, run_as_user=True, **options)[-1]
    return base64.b64decode(encoded).decode('utf-16le')


@pytest.fixture
def play(windows_vm, tmp_path):
    """Run the script for *command* against task *states*; the port opens after query ``port_at`` (-1: never)."""
    pwsh = shutil.which('pwsh')
    if pwsh is None:
        pytest.skip('PowerShell is not installed')

    def run(states, command='powercfg /change x 0', port_at=-1, **options):
        kept = tmp_path / 'kept.ps1'
        script = _script(windows_vm, command, **options)
        (guest_path,) = set(re.findall(r"C:\\Windows\\Temp\\adare_?\w*\.ps1", script))
        script = script.replace(guest_path, str(tmp_path / 'task.ps1'))
        stubs = STUBS.replace('@STATES@', json.dumps(['|'.join(state) for state in states])).replace(
            '@PORT_AT@', str(port_at)
        )
        runner = tmp_path / 'runner.ps1'
        report = tmp_path / 'report.txt'
        runner.write_text(
            stubs.replace('@KEPT@', str(kept))
            + f"try {{ {script} }} finally {{ \"$global:slept $global:ports $($global:create -join '|')\""
            + f" | Out-File '{report}' }}"
        )
        done = subprocess.run([pwsh, '-NoProfile', '-File', str(runner)], capture_output=True, text=True, timeout=60)
        slept, ports, create = report.read_text().strip().split(' ', 2)
        return SimpleNamespace(
            code=done.returncode,
            stderr=done.stderr,
            slept=float(slept),
            port_checks=int(ports),
            create=create.split('|'),
            guest_script=kept.read_text().rstrip('\n'),
            script_removed=not (tmp_path / 'task.ps1').exists(),
        )

    return run


class TestCommandInTheUsersSession:
    def test_a_finished_command_succeeds_at_once_and_ignores_the_agent_port(self, play):
        result = play([NOT_RUN_YET, RUNNING, ('Ready', '0')])
        assert result.code == 0, result.stderr
        assert result.slept < 5  # not a fixed 30 s
        assert result.port_checks == 0
        assert result.script_removed

    def test_a_failed_command(self, play):
        result = play([RUNNING, ('Ready', '1')])
        assert result.code == 1
        assert 'result=1' in result.stderr
        assert 'FATAL' not in result.stderr

    def test_not_run_yet_is_not_finished(self, play):
        """A task that never starts (nobody logged in) fails after the full wait, not before."""
        result = play([NOT_RUN_YET])
        assert result.code == 1
        assert 29 <= result.slept <= 31

    def test_a_command_still_running_after_the_wait_counts_as_started(self, play):
        result = play([RUNNING])
        assert result.code == 0
        assert 29 <= result.slept <= 31

    def test_quotes_and_variables_reach_the_script_unchanged(self, play):
        command = """Write-Output 'it''s' "$env:TEMP"; & "C:\\a b\\x.exe" -c 'print("x")'"""
        result = play([('Ready', '0')], command)
        assert result.guest_script == command

    def test_user_and_password_are_literals(self, play, windows_vm):
        windows_vm.password = "pa'ss$x"
        result = play([('Ready', '0')], admin=True)
        create = result.create
        assert create[create.index('/RU') + 1] == 'adare'
        assert create[create.index('/RP') + 1] == "pa'ss$x"
        assert create[create.index('/RL') + 1] == 'HIGHEST'
        assert '/IT' in create


class TestAgentStart:
    def test_returns_as_soon_as_the_port_listens(self, play):
        result = play([RUNNING], port_at=2, **AGENT_LOGS)
        assert result.code == 0, result.stderr
        assert result.slept < 5

    def test_a_crashing_agent_is_reported_at_once(self, play):
        result = play([RUNNING, ('Ready', '1')], **AGENT_LOGS)
        assert result.code == 1
        assert result.slept < 5
        assert 'task_status=Ready, rc=1' in result.stderr  # the values, not the variable names

    def test_an_agent_that_exits_is_fatal_even_with_exit_code_zero(self, play):
        result = play([RUNNING, ('Ready', '0')], **AGENT_LOGS)
        assert result.code == 1
        assert 'FATAL' in result.stderr

    def test_an_agent_left_in_the_background_gets_its_time(self, play):
        """The task ends at once, the port opens later."""
        result = play([('Ready', '0')], port_at=6, **AGENT_LOGS)
        assert result.code == 0, result.stderr
        assert result.slept < 5

    def test_a_slow_agent_keeps_its_thirty_seconds(self, play):
        result = play([NOT_RUN_YET, RUNNING], **AGENT_LOGS)
        assert result.code == 0
        assert 29 <= result.slept <= 31

    def test_output_goes_to_the_logs(self, play):
        result = play([RUNNING], 'adarevm', port_at=0, **AGENT_LOGS)
        assert result.guest_script == (
            r'adarevm 2>>"C:\Windows\Temp\adarevm_stderr.log" 1>>"C:\Windows\Temp\adarevm_stdout.log"'
        )


def test_two_commands_never_share_a_task_or_a_script(windows_vm):
    """The task fires a second time two minutes later: it must not find the script of a later command."""
    names = [
        set(re.findall(r"adare_task_\w+|adare_?\w*\.ps1", _script(windows_vm, command))) for command in ('one', 'two')
    ]
    assert all(len(found) == 2 for found in names)
    assert names[0].isdisjoint(names[1])


def test_the_agent_start_uses_the_logs_the_script_looks_for():
    """The port is only awaited for a command writing to the agent's logs: both callers must do so."""
    from pathlib import Path

    from adare.backend.experiment import agent_lifecycle, vm_test_ova

    for module in (agent_lifecycle, vm_test_ova):
        source = Path(module.__file__).read_text(encoding='utf-8')
        assert r"log_path = r'C:\Windows\Temp'" in source
        assert r"redirect_stdout=rf'{log_path}\adarevm_stdout.log'" in source
