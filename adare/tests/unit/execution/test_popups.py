"""``popups:`` rules against a scripted screen: a set of texts, and clicks that take one away."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from adare.backend.experiment import popups as popups_module
from adare.backend.experiment.action_executor import ActionExecutor, MachineHandles
from adare.backend.experiment.target_resolver import TargetMatch
from adare.backend.experiment.variable_resolver import VariableResolver
from adare.types.playbook import parse_playbook_text

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

RULE = """
popups:
  - when: {exists: {text: Update}}
    actions:
      - click: {target: {text: Later}}
    max: 2
"""


class Screen:
    """While ``Update`` is on the screen it covers everything but its button. ``again`` more follow."""

    def __init__(self, *texts, again=0):
        self.texts, self.again = set(texts), again
        self.clicks, self.searches = [], []
        self.client = SimpleNamespace(is_hostside=True)

    async def resolve_target(self, target, _frame):
        self.searches.append(target.text)
        hidden = 'Update' in self.texts and target.text not in ('Update', 'Later')
        if target.text not in self.texts or hidden:
            return None
        return TargetMatch(coordinates=(sorted(self.texts).index(target.text), 0), confidence=1.0, method='text')

    async def click(self, x, _y, _kind='left'):
        text = sorted(self.texts)[x]
        self.clicks.append(text)
        if text == 'Later':
            if self.again:
                self.again -= 1
            else:
                self.texts -= {'Update', 'Later'}
        return {'status': 'success'}


def run_on(playbook, **screens):
    machines = {name: MachineHandles(client=s.client, target_resolver=s, vm_os='linux') for name, s in screens.items()}
    executor = ActionExecutor(machines=machines, playbook=playbook, execution_context={})
    executor.clock.probe = AsyncMock(return_value=None)
    gui = executor.simple_actions.gui_executor
    by_client = {id(screen.client): screen for screen in screens.values()}

    async def click(x, y, kind='left'):
        return await by_client[id(executor.client)].click(x, y, kind)

    gui.click = click
    executor.target_resolution._take_screenshot = AsyncMock(return_value='frame')
    executor.simple_actions.effect_probe.mode = 'off'
    return executor


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(popups_module, '_CLOSING_TIME', 0)


def playbook(steps, rules=RULE):
    return parse_playbook_text(f'settings: {{effect_check: "off"}}\nactions:\n{steps}\n{rules}')


CLICK = '  - click: {target: {text: Save}}'


async def play(executor):
    resolver = VariableResolver(variable_registry=None)
    return [await executor.execute_action(step, variable_resolver=resolver) for step in executor.playbook.actions]


async def test_a_step_that_finds_its_target_looks_for_nothing_else():
    screen = Screen('Save')
    (result,) = await play(run_on(playbook(CLICK), main=screen))
    assert result.success and 'popups' not in result.data
    assert screen.searches == ['Save']


async def test_a_popup_is_closed_and_the_step_goes_on():
    screen = Screen('Save', 'Update', 'Later')
    (result,) = await play(run_on(playbook(CLICK), main=screen))
    assert result.success
    assert screen.clicks == ['Later', 'Save']
    assert result.data['popups'] == ['popups rule 1 (exists Update)']


async def test_a_missing_target_without_a_popup_fails_as_before():
    screen = Screen('Other')
    executor = run_on(playbook(CLICK), main=screen)
    (result,) = await play(executor)
    assert not result.success and not screen.clicks
    assert executor.target_resolution.last_target.text == 'Save'  # not the pop-up: this is the evidence


async def test_a_popup_that_keeps_coming_ends_at_max():
    screen = Screen('Save', 'Update', 'Later', again=9)
    (result,) = await play(run_on(playbook(CLICK), main=screen))
    assert not result.success
    assert screen.clicks == ['Later', 'Later']


async def test_a_rule_whose_button_is_missing_does_not_look_for_popups_itself():
    screen = Screen('Save', 'Update')
    (result,) = await play(run_on(playbook(CLICK), main=screen))
    assert not result.success
    assert screen.searches.count('Later') == 2  # once per use of the rule


async def test_waiting_for_a_covered_target():
    screen = Screen('Save', 'Update', 'Later')
    wait = '  - wait_until: {condition: {exists: {text: Save}}, timeout: 5, initial_delay: 0, check_interval: 0.01}'
    (result,) = await play(run_on(playbook(wait), main=screen))
    assert result.success and screen.clicks == ['Later']


async def test_a_long_wait_looks_only_now_and_then_and_once_at_its_end():
    screen = Screen('Other')
    wait = '  - wait_until: {condition: {exists: {text: Save}}, timeout: 0.3, initial_delay: 0, check_interval: 0.01}'
    (result,) = await play(run_on(playbook(wait), main=screen))
    assert not result.success
    assert screen.searches.count('Save') > 3
    assert screen.searches.count('Update') == 2


async def test_the_effect_of_a_click_that_a_popup_covers():
    screen = Screen('Save', 'Update', 'Later')
    screen.texts -= {'Update', 'Later'}
    screen.texts |= {'Saved'}
    real = screen.click

    async def click(x, y, kind='left'):
        done = await real(x, y, kind)
        if screen.clicks == ['Save']:
            screen.texts |= {'Update', 'Later'}
        return done

    screen.click = click
    step = '  - click: {target: {text: Save}, verify: {exists: {text: Saved}}, verify_timeout: 0, retries: 0}'
    (result,) = await play(run_on(playbook(step), main=screen))
    assert result.success
    assert screen.clicks == ['Save', 'Later']


async def test_a_popup_is_closed_on_the_machine_of_the_step():
    first, second = Screen('Save'), Screen('Save', 'Update', 'Later')
    machines = '\nmachines: {one: {environment: a}, two: {environment: b}}'
    steps = '  - click: {target: {text: Save}, machine: two}'
    executor = run_on(playbook(steps, RULE + machines), one=first, two=second)
    (result,) = await play(executor)
    assert result.success
    assert (first.clicks, second.clicks) == ([], ['Later', 'Save'])


async def test_errors_name_the_rule():
    with pytest.raises(ValueError, match=r'popups rule 1, step 1.*nope'):
        playbook(CLICK, RULE.replace('click: {target: {text: Later}}', 'keyboard: {text: "{{ nope }}"}'))
    with pytest.raises(ValueError, match='[Uu]nexpected field'):
        playbook(CLICK, RULE.replace('max', 'maximum'))
    with pytest.raises(ValueError, match='max must be 1'):
        playbook(CLICK, RULE.replace('max: 2', 'max: 0'))


async def test_a_playbook_without_rules_is_unchanged():
    assert playbook(CLICK, '').popups == []
