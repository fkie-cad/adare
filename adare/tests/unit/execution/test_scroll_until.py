"""``scroll`` with ``until``: a replay scrolls until the target is there, not as often as the recording did."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import cv2
import numpy as np
import pytest
import yaml

from adare.backend.experiment.execution import gui_actions
from adare.backend.experiment.execution.simple_actions import SimpleActionsExecutor
from adare.backend.experiment.target_resolver import TargetResolutionError
from adare.database.api.playbook import PlaybookApi
from adare.types.playbook import ScrollAction, Target, parse_playbook, structure_action

pytestmark = pytest.mark.unit

VISIBLE = 9


class List:
    """A window with a list, *top* is the first visible line. Stands in for the guest and the target search."""

    def __init__(self, lines, wanted, broken=False):
        self.lines, self.wanted, self.broken = lines, wanted, broken
        self.top = 0
        self.scrolled = []
        self.target_resolver = SimpleNamespace(resolve_target=self.resolve_target)

    async def scroll(self, direction, amount):
        self.scrolled.append((direction, amount))
        step = amount if direction == 'down' else -amount
        self.top = min(max(0, self.lines - VISIBLE), max(0, self.top + step))
        return {'status': 'success'}

    async def get_current_screenshot_with_path(self, action_context=None):
        screen = np.full((400, 600, 3), 255, np.uint8)
        cv2.putText(screen, f'line {self.top}', (50, 200), cv2.FONT_HERSHEY_SIMPLEX, 2, (0, 0, 0), 3)
        return base64.b64encode(cv2.imencode('.png', screen)[1].tobytes()).decode(), None

    def begin_resolution(self):
        pass

    async def resolve_target(self, target, screen):
        if self.broken:
            raise TargetResolutionError('search failed')
        return {'x': 1} if self.top <= self.wanted < self.top + VISIBLE else None


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(gui_actions, '_LOOK_AGAIN', 0)


async def _scroll(view, amount=8):
    playbook = SimpleNamespace(settings=SimpleNamespace(effect_check='off'))
    executor = SimpleActionsExecutor(websocket_client=AsyncMock(), target_resolution_executor=view, playbook=playbook)
    executor.gui_executor = view
    return await executor.execute_scroll(ScrollAction(direction='down', amount=amount, until=Target(text='x')))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('lines', 'wanted', 'more'),
    [
        (60, 13, 1),  # as recorded
        (60, 5, 0),  # visible already
        (100, 53, 20),  # more files came first
        (100, 99, 43),  # the last line
    ],
)
async def test_it_scrolls_until_the_target_is_visible(lines, wanted, more):
    view = List(lines, wanted)
    result = await _scroll(view)
    assert result.success and view.top <= wanted < view.top + VISIBLE
    assert result.data['scrolls'] == pytest.approx(more, abs=1)


@pytest.mark.asyncio
async def test_a_list_that_still_glides_is_not_there_yet():
    """The target passes by while the list moves on."""

    class Gliding(List):
        delay, gliding = 0, 0

        async def scroll(self, direction, amount):
            self.scrolled.append((direction, amount))
            self.delay, self.gliding = 3, amount if direction == 'down' else -amount
            return {'status': 'success'}

        async def get_current_screenshot_with_path(self, action_context=None):
            if self.delay:
                self.delay -= 1
            else:
                step = (self.gliding > 0) - (self.gliding < 0)
                self.gliding -= step
                self.top = min(max(0, self.lines - VISIBLE), max(0, self.top + step))
            return await super().get_current_screenshot_with_path()

    view = Gliding(40, wanted=12)
    result = await _scroll(view, amount=20)
    assert result.success and view.gliding == 0 and view.top <= 12 < view.top + VISIBLE


@pytest.mark.asyncio
async def test_a_target_that_is_not_in_the_list_fails():
    view = List(40, wanted=1000)
    result = await _scroll(view)
    assert not result.success and 'nowhere' in result.message
    assert view.top == 0 and {direction for direction, _ in view.scrolled} == {'down', 'up'}


@pytest.mark.asyncio
async def test_an_endless_page_ends():
    result = await _scroll(List(10_000, wanted=9_000))
    assert not result.success and '80 tries' in result.message


@pytest.mark.asyncio
async def test_a_failed_search_is_not_scrolled_past():
    view = List(60, 13, broken=True)
    result = await _scroll(view)
    assert not result.success and 'search failed' in result.message and not view.scrolled


def test_until_survives_the_database(tmp_path):
    path = tmp_path / 'p.yml'
    step = {'scroll': {'direction': 'down', 'amount': 8, 'until': {'text': '^a$', 'text_match': {'mode': 'regex'}}}}
    path.write_text(yaml.safe_dump({'settings': {'idle': 0}, 'actions': [step]}))
    action = parse_playbook(path).actions[0]
    assert action.until.text == '^a$' and action.until.text_match.mode == 'regex'
    api = PlaybookApi.__new__(PlaybookApi)
    stored = json.loads(json.dumps(api._action_to_parameters_json(action)))
    assert stored['until']['text'] == '^a$'
    assert structure_action({'scroll': stored}).until.text_match.mode == 'regex'
