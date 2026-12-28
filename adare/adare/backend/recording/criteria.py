"""How reproducible is a recorded playbook? The same questions for the agent's and a person's."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

_MARKS = {'yes': '✓', 'partly': '~', 'no': '✗'}
_CHECKED_KINDS = ('click', 'drag', 'keyboard')
#: The recorder pauses this long (seconds) after a step without a check, which is listed as such already
_USUAL_PAUSE = 2.5


@dataclass(frozen=True)
class Criterion:
    question: str
    answer: str  # 'yes', 'partly' or 'no'
    detail: str = ''

    def __str__(self) -> str:
        return f'{_MARKS[self.answer]} {self.question}' + (f': {self.detail}' if self.detail else '')


def _steps(numbers: Iterable[int]) -> str:
    found = list(numbers)
    shown = ', '.join(map(str, found[:8])) + (', ...' if len(found) > 8 else '')
    return f'step{"s" if len(found) > 1 else ""} {shown}'


def _targets(kind: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    return [body[side] for side in ({'click': ('target',), 'drag': ('src', 'dst')}.get(kind, ())) if side in body]


def _by_position(target: dict[str, Any]) -> bool:
    return 'position' in target or 'x' in target.get('strategy', {}).get('ClosestToStrategy', {})


def assess(playbook: dict[str, Any], *, replays: tuple[int, int] | None = None) -> list[Criterion]:
    """The criteria for the parsed YAML of a playbook. *replays*: how many of how many worked."""
    steps = [(number, *next(iter(action.items()))) for number, action in enumerate(playbook['actions'], 1)]
    unclear, unchecked, checkable = [], [], 0
    for number, kind, body in steps:
        targets = _targets(kind, body)
        if any(_by_position(target) for target in targets):
            unclear.append(number)
        if kind in _CHECKED_KINDS:
            checkable += 1
            if 'verify' not in body:
                unchecked.append(number)
    waits = [number for number, kind, body in steps if kind == 'idle' and body.get('duration', 0) > _USUAL_PAUSE]
    last = steps[-1] if steps else (0, '', {})
    end_seen = 'verify' in last[2] or (last[1] == 'wait_until' and 'step done' in last[2].get('description', ''))

    found = [
        Criterion('Each target is unique on its screen', 'partly', f'{_steps(unclear)} also by position')
        if unclear
        else Criterion('Each target is unique on its screen', 'yes'),
        Criterion('Steps wait for the screen', 'partly', f'fixed waits in {_steps(waits)}')
        if waits
        else Criterion('Steps wait for the screen', 'yes'),
    ]
    if not unchecked:
        found.append(Criterion('The effect of each step is checked', 'yes'))
    else:
        answer = 'partly' if len(unchecked) < checkable else 'no'
        found.append(Criterion('The effect of each step is checked', answer, f'not for {_steps(unchecked)}'))
    if playbook.get('tests'):
        found.append(Criterion('The goal is checked at the end', 'yes', f'{len(playbook["tests"])} tests'))
    elif end_seen:
        found.append(Criterion('The goal is checked at the end', 'partly', 'only the last screen; add a test'))
    else:
        found.append(Criterion('The goal is checked at the end', 'no', 'add a test'))
    return [*found, _proven(replays)]


def _proven(replays: tuple[int, int] | None) -> Criterion:
    question = 'It works again from the same start'
    if not replays:
        return Criterion(question, 'no', 'not replayed yet')
    passed, total = replays
    if passed < total:
        return Criterion(question, 'no', f'{passed} of {total} replays worked')
    return Criterion(question, 'yes' if total > 1 else 'partly', f'{total} of {total} replays worked')
