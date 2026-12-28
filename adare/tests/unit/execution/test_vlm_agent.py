"""Tests for the vision-LLM GUI agent, action parser, and playbook recorder.

These run with no live vLLM: the model is stubbed and the GUI executor is a
fake. They assert (a) the action parser handles real model reply shapes and
coordinate conventions, (b) the recorder emits parse_playbook-valid YAML with
an image crop + description, and (c) the agent's step / stall budgets trip.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json

import pytest
from PIL import Image

from adare.backend.experiment.vlm.actions import parse_action
from adare.backend.experiment.vlm.agent import GuiAgent, _is_syntax_error
from adare.backend.experiment.vlm.exceptions import VLMError
from adare.backend.experiment.vlm.recorder import PlaybookRecorder
from adare.types.playbook import (
    ClickAction,
    IdleAction,
    KeyboardAction,
    WaitUntilAction,
    parse_playbook,
)

pytestmark = pytest.mark.unit


def _png_bytes(color=(30, 30, 40), w=1280, h=800) -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (w, h), color).save(buf, format='PNG')
    return buf.getvalue()


def _png_b64(**kw) -> str:
    return base64.b64encode(_png_bytes(**kw)).decode()


# ---------------------------------------------------------------------------
# Action parser
# ---------------------------------------------------------------------------


def test_parse_click_absolute():
    a = parse_action(
        '{"reasoning":"r","action":"click","x":100,"y":200,"button":"left","describe":"Next button"}',
        coord_space='absolute',
        screen_width=1280,
        screen_height=800,
    )
    assert a.kind == 'click'
    assert (a.x, a.y) == (100, 200)
    assert a.describe == 'Next button'


def test_parse_click_normalized_1000_scales_to_pixels():
    a = parse_action(
        '{"action":"click","x":500,"y":500,"describe":"centre"}',
        coord_space='normalized_1000',
        screen_width=1000,
        screen_height=800,
    )
    assert a.x == 500  # 500/1000 * 1000
    assert a.y == 400  # 500/1000 * 800


def test_parse_handles_code_fence_and_prose():
    reply = 'Sure, here is the action:\n```json\n{"action":"type","text":"adare"}\n```'
    a = parse_action(reply)
    assert a.kind == 'type'
    assert a.text == 'adare'


def test_parse_done_and_key():
    assert parse_action('{"action":"done","summary":"installed"}').summary == 'installed'
    assert parse_action('{"action":"key","combo":"ctrl+a"}').combo == 'ctrl+a'


def test_parse_rejects_unknown_and_malformed():
    with pytest.raises(VLMError):
        parse_action('{"action":"teleport"}')
    with pytest.raises(VLMError):
        parse_action('not json at all')
    with pytest.raises(VLMError):
        parse_action('{"action":"click","describe":"missing coords"}', screen_width=100, screen_height=100)


@pytest.mark.parametrize(
    'reply',
    [
        '{"action":"type","text":"if (a) { b }"}',
        '{"action":"type","text":"only } closes"}',
        '{"action":"type","text":"{ opens"} and then I will {check}',
        'I use:\n```json\n{"action":"type","text":"{x}"}\n```\nas {asked}',
    ],
)
def test_parse_accepts_braces_in_strings(reply):
    assert parse_action(reply).kind == 'type'


@pytest.mark.parametrize('amount', ['many', None, [3], {}, True, '1e999'])
def test_parse_reports_a_bad_scroll_amount_as_repairable(amount):
    with pytest.raises(VLMError, match='amount'):
        parse_action(json.dumps({'action': 'scroll', 'amount': amount}))


def test_parse_scroll_amount():
    assert parse_action('{"action":"scroll","direction":"up","amount":"2"}').amount == 2
    assert parse_action('{"action":"scroll"}').amount == 3


@pytest.mark.parametrize('x', ['1e999', True, {'px': 1}])
def test_parse_reports_a_bad_coordinate_as_repairable(x):
    with pytest.raises(VLMError, match='x/y'):
        parse_action(json.dumps({'action': 'click', 'x': x, 'y': 1}), screen_width=100, screen_height=100)


@pytest.mark.parametrize('reply', ['{"action":"click","x":1', '{"action": click}'])
def test_broken_json_is_repaired_without_another_look_at_the_screen(reply):
    with pytest.raises(VLMError) as error:
        parse_action(reply)
    assert _is_syntax_error(error.value)


# ---------------------------------------------------------------------------
# Recorder -> parse_playbook round-trip
# ---------------------------------------------------------------------------


def test_recorder_emits_valid_playbook(tmp_path):
    rec = PlaybookRecorder(tmp_path / 'gui_kubuntu.play.yaml', goal='install kubuntu')
    png = _png_bytes()
    rec.record_click(png, 640, 400, 'the Install button')
    rec.record_type('adare', 'username field')
    rec.record_key('enter', 'confirm')
    rec.record_wait('the partitioning screen')
    rec.record_idle(2.0)
    path = rec.finalize()

    # Sidecar + image crop exist.
    assert rec.meta_path.exists()
    imgs = list((tmp_path / 'img').glob('*.png'))
    assert len(imgs) == 1

    # Re-parses through ADARE's own loader.
    pb = parse_playbook(path)
    kinds = [type(a).__name__ for a in pb.actions]
    # every click is preceded by a wait_until gate on its own image crop
    assert kinds == [
        'WaitUntilAction',
        'ClickAction',
        'IdleAction',  # nothing shows that the click is done
        'KeyboardAction',
        'KeyboardAction',
        'WaitUntilAction',
        'IdleAction',
    ]

    gate = pb.actions[0]
    assert isinstance(gate, WaitUntilAction)
    assert gate.condition.exists.image == imgs[0].name

    click = pb.actions[1]
    assert isinstance(click, ClickAction)
    assert click.target.image == imgs[0].name
    assert click.description == 'the Install button'

    typed = pb.actions[3]
    assert isinstance(typed, KeyboardAction) and typed.text == 'adare'
    pressed = pb.actions[4]
    assert isinstance(pressed, KeyboardAction) and pressed.key == 'enter'

    wait = pb.actions[5]
    assert isinstance(wait, WaitUntilAction)
    assert wait.condition.exists.text == 'the partitioning screen'

    assert isinstance(pb.actions[6], IdleAction)


def test_recorder_key_combination(tmp_path):
    rec = PlaybookRecorder(tmp_path / 'p.play.yaml')
    rec.record_key('ctrl+alt+t', 'open terminal')
    pb = parse_playbook(rec.finalize())
    assert pb.actions[0].combination == ['ctrl', 'alt', 't']


def test_recorder_refuses_empty(tmp_path):
    from adare.backend.experiment.vlm.exceptions import PlaybookRecordingError

    rec = PlaybookRecorder(tmp_path / 'empty.play.yaml')
    with pytest.raises(PlaybookRecordingError):
        rec.finalize()


# ---------------------------------------------------------------------------
# Agent loop (stubbed model + executor)
# ---------------------------------------------------------------------------


class _FakeClient:
    """Scripted stand-in for VLMClient."""

    def __init__(self, replies):
        self._replies = list(replies)
        self.calls = 0

    @staticmethod
    def image_content(b64):
        return {'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{b64}'}}

    @staticmethod
    def text_content(text):
        return {'type': 'text', 'text': text}

    async def chat(self, messages, *, temperature=0.0, max_tokens=1024):
        self.calls += 1
        if self._replies:
            return self._replies.pop(0)
        return '{"action":"note"}'


class _FakeExecutor:
    """Fake AbstractGUIExecutor; screenshots vary per call unless frozen."""

    def __init__(self, frozen=False):
        self.frozen = frozen
        self.n = 0
        self.clicks = []
        self.keys = []

    async def screenshot(self, region=None):
        self.n += 1
        shade = 30 if self.frozen else min(255, 30 + self.n * 5)
        return {'status': 'success', 'image': {'data': _png_b64(color=(shade, shade, shade)), 'format': 'png'}}

    async def click(self, x, y, button_type='left'):
        self.clicks.append((x, y, button_type))
        return {'status': 'success'}

    async def keyboard(self, action_type, value):
        self.keys.append((action_type, value))
        return {'status': 'success'}

    async def scroll(self, direction, amount):
        return {'status': 'success'}

    async def drag(self, x1, y1, x2, y2):
        return {'status': 'success'}


@pytest.mark.asyncio
async def test_agent_happy_path_records_playbook(tmp_path):
    replies = [
        '{"action":"click","x":640,"y":400,"describe":"Install button"}',
        '{"action":"type","text":"adare","describe":"username"}',
        '{"action":"key","combo":"enter","describe":"confirm"}',
        '{"action":"wait","until_describe":"the next screen"}',
        '{"action":"done","summary":"installation complete"}',
    ]
    executor = _FakeExecutor()
    recorder = PlaybookRecorder(tmp_path / 'gui.play.yaml', goal='install')
    agent = GuiAgent(
        executor,
        _FakeClient(replies),
        'install kubuntu',
        recorder=recorder,
        run_dir=tmp_path / 'run',
        max_steps=20,
        step_settle_seconds=0,
    )
    result = await agent.run()

    assert result.success is True
    assert result.summary == 'installation complete'
    assert executor.clicks == [(640, 400, 'left')]
    assert ('type', 'adare') in executor.keys

    # A valid playbook was produced.
    assert result.playbook_path is not None
    pb = parse_playbook(result.playbook_path)
    assert [type(a).__name__ for a in pb.actions] == [
        'WaitUntilAction',
        'ClickAction',
        'IdleAction',  # nothing shows that the click is done
        'KeyboardAction',
        'KeyboardAction',
        'WaitUntilAction',
    ]
    # The illustrated report exists.
    assert (tmp_path / 'run' / 'install_report.md').exists()


@pytest.mark.asyncio
async def test_agent_trips_max_steps(tmp_path):
    executor = _FakeExecutor(frozen=False)  # varies → not a stall
    agent = GuiAgent(
        executor,
        _FakeClient(['{"action":"note"}'] * 10),
        'goal',
        max_steps=3,
        stall_limit=99,
        step_settle_seconds=0,
    )
    result = await agent.run()
    assert result.success is False
    assert 'max steps' in result.reason


@pytest.mark.asyncio
async def test_agent_trips_stall(tmp_path):
    executor = _FakeExecutor(frozen=True)  # identical screen every step
    agent = GuiAgent(
        executor,
        _FakeClient(['{"action":"note"}'] * 10),
        'goal',
        max_steps=50,
        stall_limit=3,
        step_settle_seconds=0,
    )
    result = await agent.run()
    assert result.success is False
    assert 'stall' in result.reason


CLICK = '{"action":"click","x":640,"y":400,"describe":"Install button"}'
NOTE = '{"action":"note"}'


class _BlindExecutor(_FakeExecutor):
    """The screen can only be captured ``shots`` times."""

    def __init__(self, shots):
        super().__init__()
        self.shots = shots

    async def screenshot(self, region=None):
        if self.n >= self.shots:
            return {'status': 'error', 'message': 'QMP connection lost'}
        return await super().screenshot(region)


def _agent(tmp_path, executor, replies, **options):
    options = {'step_settle_seconds': 0, 'max_steps': 9, 'run_dir': tmp_path / 'run', **options}
    recorder = PlaybookRecorder(tmp_path / 'gui.play.yaml', goal='install')
    return GuiAgent(executor, _FakeClient(replies), 'install', recorder=recorder, generate_verify=False, **options)


@pytest.mark.asyncio
async def test_a_lost_screen_keeps_the_playbook_and_the_report(tmp_path):
    result = await _agent(tmp_path, _BlindExecutor(shots=2), [CLICK, CLICK]).run()
    assert not result.success
    assert 'QMP connection lost' in result.reason
    assert len(result.steps) == 2
    assert result.playbook_path.exists() and result.report_path.exists()


@pytest.mark.asyncio
async def test_a_decision_that_cannot_be_repaired_ends_the_run(tmp_path):
    result = await _agent(tmp_path, _FakeExecutor(), ['no', 'no', 'no', 'no']).run()
    assert not result.success and result.reason.startswith('model decision failed')


@pytest.mark.asyncio
async def test_wall_clock_budget(tmp_path):
    result = await _agent(tmp_path, _FakeExecutor(), [], wall_clock_seconds=-1).run()
    assert result.reason == 'wall-clock budget exceeded'


@pytest.mark.asyncio
async def test_stop_and_cancel_end_the_run_but_a_foreign_cancel_does_not(tmp_path):
    agent = _agent(tmp_path, _FakeExecutor(), [NOTE])
    agent.request_stop()
    assert (await agent.run()).reason == 'interrupted by user'

    async def cancelled():
        raise asyncio.CancelledError

    agent.executor.screenshot = cancelled
    agent._stop_requested = False
    with pytest.raises(asyncio.CancelledError):
        await agent.run()


@pytest.mark.asyncio
async def test_a_stall_offers_a_restart_once(tmp_path):
    restarts = []

    async def restart(memory_mb):
        restarts.append(memory_mb)
        return 'restarted'

    replies = [NOTE] * 2 + ['{"action":"restart_vm","memory_mb":"8192"}'] + [NOTE] * 9
    agent = _agent(tmp_path, _FakeExecutor(frozen=True), replies, stall_limit=2, max_steps=20, restart_vm=restart)
    result = await agent.run()
    assert restarts == [8192]
    assert 'stalled' in result.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('choice', 'clicks', 'status', 'reason'),
    [
        ('skip', 0, ['skipped', 'done'], 'agent reported done'),
        ('approve', 1, ['success', 'done'], 'agent reported done'),
        ('quit', 0, [], 'stopped by user'),
    ],
)
async def test_interactive_gate(tmp_path, choice, clicks, status, reason):
    agent = _agent(tmp_path, _FakeExecutor(), [CLICK, '{"action":"done"}'], interactive=True)
    choices = [choice, 'approve']

    async def confirm(action, index):
        return choices.pop(0)

    agent._confirm_step = confirm
    result = await agent.run()
    assert len(agent.executor.clicks) == clicks
    assert [step.result_status for step in result.steps] == status
    assert result.reason == reason
    if choice == 'skip':
        assert 'user skipped: Install button' in agent._history[0]


# ---------------------------------------------------------------------------
# One sub-goal of the planning agent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('replies', 'options', 'reason'),
    [
        ([CLICK, '{"action":"step_done"}'], {}, 'step_done'),
        (['{"action":"done"}'], {}, 'done'),
        ([NOTE] * 9, {'max_steps': 2}, 'reached sub-goal step budget (2)'),
        (['no'] * 9, {}, 'model decision failed'),
    ],
)
async def test_subgoal_returns_why_it_ended(tmp_path, replies, options, reason):
    agent = _agent(tmp_path, _FakeExecutor(), replies, hints=['be quick'])
    assert (await agent.execute_subgoal('open the menu', 'PLAN: ...', **options)).startswith(reason)
    assert agent.hints == ['be quick'] and agent._subgoal is None


@pytest.mark.asyncio
async def test_subgoal_ends_at_a_stall_and_at_a_lost_screen(tmp_path):
    agent = _agent(tmp_path, _FakeExecutor(frozen=True), [NOTE] * 9)
    assert 'stalled' in await agent.execute_subgoal('x', stall_limit=2)
    agent = _agent(tmp_path, _BlindExecutor(shots=1), [NOTE] * 9)
    assert 'QMP connection lost' in await agent.execute_subgoal('x')


@pytest.mark.asyncio
async def test_subgoal_is_part_of_the_prompt(tmp_path):
    agent = _agent(tmp_path, _FakeExecutor(), [])
    prompts = []

    async def chat(messages, **_):
        prompts.append(messages[1]['content'][0]['text'])
        return '{"action":"step_done"}'

    agent.client.chat = chat
    await agent.execute_subgoal('open the menu', 'PLAN: one step')
    assert 'SUB-GOAL (focus only on this now): open the menu' in prompts[0]
    assert '- PLAN: one step' in prompts[0]


@pytest.mark.asyncio
async def test_step_done_does_not_end_a_run_of_the_whole_goal(tmp_path):
    result = await _agent(tmp_path, _FakeExecutor(), ['{"action":"step_done"}', '{"action":"done"}']).run()
    assert result.success and len(result.steps) == 2
