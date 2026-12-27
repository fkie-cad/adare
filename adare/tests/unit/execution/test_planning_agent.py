"""PlanningAgent: plan, execute, verify, backtrack, re-plan. Model, VM and checkpoints are fakes."""

import json

import pytest

from adare.backend.experiment.vlm.exceptions import AgentError, VLMError
from adare.backend.experiment.vlm.planning_agent import PlanningAgent

pytestmark = pytest.mark.unit


def plan(*texts):
    return json.dumps({'steps': [{'text': text, 'success': f'{text} is done'} for text in texts]})


class _Recorder:
    def __init__(self):
        self.steps = []
        self.gates = []

    def mark(self):
        return len(self.steps)

    def rollback(self, mark):
        del self.steps[mark:]

    async def record_step_done(self, start, done, confirm, success, search=None):
        self.gates.append(success)


class _Executor:
    """Stands in for GuiAgent; ``subgoals`` lists what it was asked to do."""

    goal = 'install'

    def __init__(self, reason='step_done'):
        self.recorder = _Recorder()
        self.reason = reason
        self.subgoals = []
        self.contexts = []
        self.finished = None
        self.shots_left = 1000
        self._stop_requested = False
        self.search = None

    async def _capture(self):
        self.shots_left -= 1
        if self.shots_left < 0:
            raise AgentError('Screenshot failed: QMP connection lost')
        return 'b64', b'png', 10, 10

    async def execute_subgoal(self, text, context, *, max_steps, stall_limit):
        self.subgoals.append(text)
        self.contexts.append(context)
        self.recorder.steps.append(text)
        return self.reason

    def _finish(self, success, reason, *, summary=''):
        self.finished = (success, reason, summary)
        return self.finished


class _Planner:
    text_content = image_content = staticmethod(lambda value: value)

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []

    async def chat(self, messages, **_):
        self.prompts.append(messages[1]['content'][0])
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class _Run:
    def __init__(self, planner, verdicts=(), executor=None, **limits):
        self.vm = []
        self.verdicts = list(verdicts)
        self.executor = executor or _Executor()
        self.planner = planner

        async def checkpoint(name):
            self.vm.append(('checkpoint', name))

        async def restore(name):
            self.vm.append(('restore', name))

        async def verify(success):
            return (self.verdicts.pop(0), 'not there yet') if self.verdicts else (True, '')

        self.agent = PlanningAgent(
            self.executor, planner, checkpoint=checkpoint, restore=restore, verify=verify, **limits
        )


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def sleep(_seconds):
        pass

    monkeypatch.setattr('adare.backend.experiment.vlm.planning_agent.asyncio.sleep', sleep)


@pytest.mark.asyncio
async def test_every_subgoal_is_executed_and_becomes_a_gate():
    run = _Run(_Planner(plan('open', 'save')))
    assert await run.agent.run() == (True, 'all sub-goals verified', 'open; save')
    assert run.executor.subgoals == ['open', 'save']
    assert run.executor.recorder.gates == ['open is done', 'save is done']
    assert '[x] 1. open' in run.executor.contexts[1] and '[>] 2. save' in run.executor.contexts[1]


@pytest.mark.asyncio
async def test_a_failed_attempt_is_undone_and_retried_with_the_reason():
    run = _Run(_Planner(plan('open')), verdicts=[False, True])
    success, *_ = await run.agent.run()
    assert success
    assert run.vm == [('checkpoint', 'plan_sg0_0'), ('restore', 'plan_sg0_0')]
    assert run.executor.recorder.steps == ['open']  # only the attempt that passed
    assert 'Reason it failed: not there yet' in run.executor.contexts[1]


@pytest.mark.asyncio
async def test_the_rest_is_planned_again_when_retries_run_out():
    planner = _Planner(plan('open', 'save'), plan('save as'))
    run = _Run(planner, verdicts=[True, False, True], retry_limit=0)
    success, _reason, summary = await run.agent.run()
    assert success and summary == 'open; save as'
    assert '- open' in planner.prompts[1] and 'not there yet' in planner.prompts[1]
    assert run.executor.recorder.steps == ['open', 'save as']


@pytest.mark.asyncio
async def test_gives_up_when_replanning_does_not_help():
    run = _Run(_Planner(plan('open'), plan('try')), verdicts=[False] * 4, retry_limit=1, replan_limit=1)
    success, reason, _ = await run.agent.run()
    assert not success and 'after 1 retries and 1 re-plan(s)' in reason
    assert run.executor.recorder.steps == []


@pytest.mark.asyncio
async def test_an_interruption_ends_the_run_without_a_check():
    run = _Run(_Planner(plan('open')), executor=_Executor('interrupted by user'), verdicts=[False])
    assert (await run.agent.run())[:2] == (False, 'interrupted by user')
    assert run.verdicts == [False]


@pytest.mark.asyncio
async def test_a_lost_screen_keeps_what_was_recorded():
    executor = _Executor()
    executor.shots_left = 4  # plan, start and the two frames of the first gate
    run = _Run(_Planner(plan('open', 'save')), executor=executor)
    success, reason, _ = await run.agent.run()
    assert not success and 'QMP connection lost' in reason
    assert executor.recorder.steps == ['open']


@pytest.mark.asyncio
@pytest.mark.parametrize('answer', [VLMError('model unreachable'), '{"steps": []}', 'no plan'])
async def test_a_failed_replan_keeps_what_was_recorded(answer):
    run = _Run(_Planner(plan('open', 'save'), answer), verdicts=[True, False], retry_limit=0)
    success, reason, _ = await run.agent.run()
    assert not success and reason
    assert run.executor.recorder.steps == ['open']
