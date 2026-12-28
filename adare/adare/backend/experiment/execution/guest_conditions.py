"""The ``wait_until`` conditions that ask the guest instead of the screen: ``file_exists``, ``process_running``."""

from __future__ import annotations

import base64
from typing import Any, Protocol

from adare.backend.experiment.host_services.guest_file_proxy import powershell_literal, shell_glob_word
from adare.backend.experiment.target_resolver import TargetResolutionError
from adare.types.playbook import WaitUntilAction

_TIMEOUT = 20.0  # seconds
_ANSWER = 'ADARE_ANSWER:'


class GuestConditionError(TargetResolutionError):
    """The guest did not answer, so nothing is known: neither true nor false."""


class GuestShell(Protocol):
    """The part of the connection to the guest that is needed here."""

    async def execute_shell(self, shell_command: str, *, shell: bool = ..., timeout: float = ...) -> dict[str, Any]: ...


# Every command ends with exit code 0: the agent reports any other one as an error of the run.


def _file_command(path: str, windows: bool) -> str:
    if windows:
        return f"'{_ANSWER}' + [int](Test-Path -Path {powershell_literal(path)} -PathType Leaf)"
    found = f'for f in {shell_glob_word(path)}; do if [ -f "$f" ]; then n=1; fi; done'
    return f'n=0; {found}; echo "{_ANSWER}$n"'


def _process_command(name: str, windows: bool) -> str:
    if windows:
        name = name[:-4] if name.lower().endswith('.exe') else name
        found = f'@(Get-Process -Name {powershell_literal(name)} -ErrorAction SilentlyContinue).Count'
        return f"'{_ANSWER}' + {found}"
    # pgrep -f reads whole command lines, also those of the shells that run this command: encoded, the name is
    # not in them. Exit code 1 means no match, a higher one no answer.
    encoded = base64.b64encode(name.encode()).decode()
    found = f'found=$(pgrep -f -- "$(echo {encoded} | base64 -d)"); code=$?'
    return f'{found}; if [ $code -le 1 ]; then echo "{_ANSWER}$(echo "$found" | grep -c .)"; fi'


def asked_in_guest(playbook: Any) -> list[str]:
    """The conditions of the playbook that need somebody in the guest who answers."""
    rules = getattr(playbook, 'popups', None) or []
    conditions = [rule.when for rule in rules]
    steps = [*(getattr(playbook, 'actions', None) or []), *(getattr(playbook, 'on_failure', None) or [])]
    steps += [step for rule in rules for step in rule.actions]
    while steps:
        step = steps.pop(0)
        steps += getattr(step, 'actions', None) or []
        if isinstance(step, WaitUntilAction):
            conditions.append(step.condition)
    leaves = [leaf for condition in conditions for leaf in condition.leaves()]
    return [leaf.label for leaf in leaves if leaf.file_exists or leaf.process_running]


async def file_exists(guest: GuestShell, path: str, guest_os: str) -> bool:
    """Whether a regular file is at ``path``; with ``* ? [ ]``: whether one matches."""
    return await _ask(guest, _file_command(path, 'windows' in guest_os.lower())) > 0


async def process_running(guest: GuestShell, name: str, guest_os: str) -> bool:
    """Whether a process runs. Linux: a regex on the command line; Windows: the name of the program."""
    return await _ask(guest, _process_command(name, 'windows' in guest_os.lower())) > 0


async def _ask(guest: GuestShell, command: str) -> int:
    try:
        answer = await guest.execute_shell(command, shell=True, timeout=_TIMEOUT)
    except (RuntimeError, OSError, TimeoutError) as e:
        raise GuestConditionError(f'the guest did not answer: {e}') from e
    for line in (answer.get('stdout') or '').splitlines():
        count = line.strip().removeprefix(_ANSWER)
        if count != line.strip() and count.isdigit():
            return int(count)
    raise GuestConditionError(f'no answer from the guest: {answer.get("stderr") or answer.get("message")}')
