"""A run as its playbook steps: what was searched, what was found and why, and what happened then.

Each step is stored as several events (start, search, input, complete). :func:`build_steps` puts them
together, so that ``adare runs report`` can show one entry per step. Nothing here is stored.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session, joinedload

from adare.backend.experiment.run_tally import event_kind
from adarelib.constants import StatusEnum

#: Below it, another candidate was almost as similar as the one that was used
CLOSE_CALL = 0.02
#: Below it, what was found does not look much like the image
WEAK_MATCH = 0.8
#: What a target can be, in the order in which it is named
TARGET_KEYS = ('image', 'icon', 'text', 'cell', 'position')
#: The search and the input of a step, which are events of their own
SEARCH, INPUT = 'FindActionCompleteEvent', 'ExecuteActionCompleteEvent'


@dataclass
class Search:
    """One search for a target on the screen."""

    target: str
    found: bool
    coordinates: list[int] | None = None
    strategy: str | None = None
    matched_text: str | None = None
    match: dict[str, Any] = field(default_factory=dict)  # TargetMatch.evidence

    def remarks(self) -> list[str]:
        """Why this place may be the wrong one."""
        found = []
        similarity, runner_up = self.match.get('similarity'), self.match.get('runner_up')
        if copies := self.match.get('equal_copies'):
            found.append(f'{self.target} was on the screen {copies} times, the top left one was used')
        equal_text = runner_up is not None and similarity is not None and similarity - runner_up < CLOSE_CALL
        if self.strategy == 'ExactTextStrategy' and equal_text:
            found.append(f'{self.target} may be on the screen several times, the top left one was used')
        if not self.match.get('found_by') or similarity is None:  # a text, or nothing was found
            return found
        most_similar = self.strategy in (None, 'BestConfidenceStrategy')
        if most_similar and not copies and runner_up is not None and similarity - runner_up < CLOSE_CALL:
            found.append(f'another place was almost as similar ({runner_up:.0%} instead of {similarity:.0%})')
        if similarity < WEAK_MATCH:
            found.append(f'only {similarity:.0%} similar to {self.target}')
        return found


@dataclass
class Step:
    """One playbook step, or one step inside a loop or block."""

    number: str
    kind: str
    description: str = ''
    started: datetime | None = None
    seconds: float | None = None
    result: str = 'unfinished'  # success | failed | skipped | unfinished | the status of a test
    what: str | None = None  # the typed text, the command, the name of the test ...
    details: list[str] = field(default_factory=list)  # why it failed, what a test saw
    searches: list[Search] = field(default_factory=list)
    coordinates: list[int] | None = None
    effect: str | None = None
    effect_info: dict[str, Any] = field(default_factory=dict)
    attempts: int | None = None
    picture: dict[str, Any] | None = None
    index: int | None = None  # position in the playbook, from 0; None inside a loop or block
    steps: list[Step] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.result in ('success', 'skipped', 'SUCCESS', 'WARNING')

    def remarks(self) -> list[str]:
        """Why somebody should look at this step, although it may have succeeded."""
        found = []
        if self.effect == 'unchanged':
            found.append('nothing changed on the screen')
        if (self.attempts or 1) > 1:
            found.append(f'needed {self.attempts} clicks')
        for search in self.searches:
            found += search.remarks()
        return found

    def to_dict(self) -> dict[str, Any]:
        data = {key: value for key, value in asdict(self).items() if value not in (None, '', [], {})}
        data['started'] = self.started.isoformat() + 'Z' if self.started else None
        data['searches'] = [
            {k: v for k, v in asdict(search).items() if v not in (None, {})} for search in self.searches
        ]
        data['remarks'] = self.remarks()
        data['steps'] = [step.to_dict() for step in self.steps]
        return {key: value for key, value in data.items() if value not in (None, [])}


def load_steps(session: Session, run_id: str) -> list[Step]:
    """The steps of a run in the order they ran."""
    from adare.database.models.project_models import Event, TestEvent

    events = session.query(Event).filter(Event.experiment_run_id == run_id).order_by(Event.timestamp, Event.id).all()
    tests = {
        event.id: event
        for event in session.query(TestEvent)
        .options(joinedload(TestEvent.result), joinedload(TestEvent.abstract_test))
        .filter(TestEvent.experiment_run_id == run_id)
    }
    return build_steps([tests.get(event.id, event) for event in events])


def build_steps(events: list) -> list[Step]:
    """Put the start, search, input and complete events of each step together."""
    steps: dict[str, Step] = {}
    top: list[Step] = []
    for event in events:
        data = _data(event)
        kind = event_kind(event.event_type_specific)
        if not event.event_type_specific or not event.event_group_id:
            continue
        name = data.get('__class__', '')
        if data.get('sequence_order') == -1 and name.startswith(('Find', 'Execute')):
            if name == SEARCH and (parent := steps.get(event.parent_group_id or '')):
                parent.searches.append(_search(event, data))
            continue
        step = steps.get(event.event_group_id)
        if step is None:
            parent = steps.get(event.parent_group_id or '')
            siblings = parent.steps if parent else top
            prefix = f'{parent.number}.' if parent else ''
            step = Step(f'{prefix}{len(siblings) + 1}', kind, started=event.timestamp)
            step.index = None if parent else data.get('sequence_order')
            siblings.append(step)
            steps[event.event_group_id] = step
        _add(step, event, data)
    return top


def _data(event) -> dict[str, Any]:
    try:
        data = json.loads(getattr(event, 'action_data', None) or '{}')
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _search(event, data: dict[str, Any]) -> Search:
    target = data.get('target_info') or {}
    return Search(
        target=_target(target) or 'target',
        found=bool(event.success),
        coordinates=data.get('coordinates'),
        strategy=target.get('strategy'),
        matched_text=data.get('matched_text'),
        match=data.get('match') or {},
    )


def _target(info: dict[str, Any]) -> str | None:
    return next((str(info[key]) for key in TARGET_KEYS if info.get(key)), None)


def _add(step: Step, event, data: dict[str, Any]) -> None:
    """Take over what one start or complete event knows about *step*."""
    if not str(data.get('action_description') or '').startswith('command: execute '):  # says what `what` says
        step.description = data.get('action_description') or step.description
    what = next(
        (
            data[key]
            for key in ('command_executed', 'command', 'text', 'combination', 'key', 'test_name')
            if data.get(key)
        ),
        None,
    )
    if step.kind == 'wait_until':
        what = data.get('condition') or _target(data.get('target_info') or {})
    if getattr(event, 'abstract_test', None) is not None:
        what = event.abstract_test.name
    if what:
        step.what = ' + '.join(map(str, what)) if isinstance(what, list) else str(what)
    if not str(event.event_type_specific).endswith('_complete'):
        return
    step.seconds = event.execution_time
    step.result = 'skipped' if data.get('skipped') else 'success' if event.success else 'failed'
    step.coordinates = data.get('coordinates') or data.get('dest_coordinates')
    step.effect, step.effect_info = data.get('effect'), data.get('effect_info') or {}
    step.attempts, step.picture = data.get('click_attempts'), data.get('picture')
    if error := data.get('error_message') or event.error:
        step.details.append(str(error))
    result = getattr(event, 'result', None)
    if result is not None:
        step.result = StatusEnum(int(result.status_id)).name
        step.details += _lines(result.details)


def _lines(details: Any) -> list[str]:
    with contextlib.suppress(json.JSONDecodeError):
        details = json.loads(details) if isinstance(details, str) else details
    return [str(line) for line in (details if isinstance(details, list) else [details]) if line]


def all_steps(steps: list[Step]) -> list[Step]:
    """The steps with all steps inside loops and blocks, in reading order."""
    return [found for step in steps for found in (step, *all_steps(step.steps))]
