"""PowerShell text for Windows guests: literals, and the script that leaves session 0."""

import uuid

# Upper bound for a command in the user's session. One still running then counts as started.
RUN_AS_USER_WAIT_SECONDS = 30

# The agent start is recognised by its log: only there is success a listening port, not the end of the task.
AGENT_STDOUT_LOG = r'C:\Windows\Temp\adarevm_stdout.log'
AGENT_STDERR_LOG = r'C:\Windows\Temp\adarevm_stderr.log'
AGENT_PORT = 18765


def ps_quote(value: str) -> str:
    """PowerShell single-quoted string literal (no expansion; ``'`` is doubled)."""
    return "'" + value.replace("'", "''") + "'"


# Status and Last Result of the task. 267011 (0x41303) = has not run yet, 267009 (0x41301) = is running.
_TASK_STATE = (
    "$info = schtasks /Query /TN $t /V /FO CSV | ConvertFrom-Csv; $status = $info.Status; $rc = $info.'Last Result'; "
    "$finished = $info -and $status -notin 'Running', 'Queued' -and $rc -notin '267011', '0x00041303', '267009', '0x00041301'; "
)

_WAIT_FOR_END = (
    f"foreach ($i in 1..{RUN_AS_USER_WAIT_SECONDS * 2}) {{ {_TASK_STATE}"
    "if ($finished) { break }; Start-Sleep -Milliseconds 500 }; "
)

# A task that ended well may have left the agent running in the background: only a failure ends the wait early.
_WAIT_FOR_AGENT = (
    f"foreach ($i in 1..{RUN_AS_USER_WAIT_SECONDS * 2}) {{ {_TASK_STATE}"
    f"$port = netstat -ano | Select-String ':{AGENT_PORT}.*LISTENING'; "
    "if ($port -or ($finished -and $rc -ne '0')) { break }; Start-Sleep -Milliseconds 500 }; "
)

_CHECK_AGENT = (
    "if ($port) { exit 0 }; "
    "if ($status -ne 'Running') { "
    "[Console]::Error.WriteLine("
    f"\"FATAL: adarevm exited (task_status=$status, rc=$rc) and port {AGENT_PORT} is not listening\"); "
    f"foreach ($log in '{AGENT_STDERR_LOG}', '{AGENT_STDOUT_LOG}') {{ if (Test-Path $log) {{ "
    "[Console]::Error.WriteLine(\"=== $log ===\"); "
    "Get-Content $log -Tail 50 | ForEach-Object { [Console]::Error.WriteLine($_) } } }; "
    "exit 1 }; "
)


def run_as_user_script(
    command: str, user: str, password: str, *, admin: bool, hidden_window: bool, starts_agent: bool
) -> str:
    """Run *command* in the logged-in user's session, through a scheduled task.

    Guest-agent commands run in session 0, which has no desktop. The script waits, at most
    ``RUN_AS_USER_WAIT_SECONDS``, for the task to end (``starts_agent``: for the agent's port) and
    exits 0 if the task succeeded or still runs, else 1.
    """
    # Own names per call: the /SC ONCE trigger fires again two minutes later, and must not find
    # the script of a later command.
    run_id = uuid.uuid4().hex[:8]
    window = ' -WindowStyle Hidden' if hidden_window else ''
    return (
        f"& {{ $u = {ps_quote(user)}; $p = {ps_quote(password)}; $t = 'adare_task_{run_id}'; "
        f"$script = 'C:\\Windows\\Temp\\adare_{run_id}.ps1'; "
        "$st = (Get-Date).AddMinutes(2).ToString('HH:mm'); "
        f"{ps_quote(command)} | Out-File -FilePath $script -Encoding ascii; "
        f"$c = \"powershell.exe -NoProfile{window} -ExecutionPolicy Bypass -File $script\"; "
        f"schtasks /Create /TN $t /TR \"$c\" /SC ONCE /ST $st /RU $u /RP $p /RL {'HIGHEST' if admin else 'LIMITED'} /IT /F; "
        "schtasks /Run /TN $t; "
        f"{_WAIT_FOR_AGENT if starts_agent else _WAIT_FOR_END}"
        "[Console]::Error.WriteLine(\"Task_Status: $status | Last_Result: $rc\"); "
        "Remove-Item $script -Force -ErrorAction SilentlyContinue; "
        f"{_CHECK_AGENT if starts_agent else ''}"
        "if ($status -eq 'Running' -or $rc -in '0', '267009', '0x00041301') { exit 0 }; "
        "[Console]::Error.WriteLine(\"Scheduled task failed: status=$status result=$rc\"); exit 1 }"
    )
