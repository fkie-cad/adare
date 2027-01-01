"""Control flow of a playbook: loop, block, wait_until, stop, continue and their conditions.

Loops and blocks run through the real ActionExecutor and VariableResolver; only the leaf
actions (idle, command) are stubs. wait_until runs on a fake clock, so nothing here sleeps.
"""

import asyncio
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from adare.backend.experiment.action_executor import ActionExecutor, ActionResult
from adare.backend.experiment.event_manager import EventManager
from adare.backend.experiment.execution import flow_control
from adare.backend.experiment.target_resolver import TargetResolutionError
from adare.backend.experiment.variable_resolver import VariableResolver
from adare.types.playbook import (
    BlockAction,
    CommandAction,
    ContinueAction,
    ExistsCondition,
    LoopAction,
    PixelChangeConstraint,
    SkipOptions,
    StopAction,
    Target,
    VariableCondition,
    WaitCondition,
    WaitUntilAction,
)
from adarelib.common.variables import VariableRegistry

pytestmark = pytest.mark.unit


def cmd(command: str) -> CommandAction:
    return CommandAction(command=command)


class Playbook:
    """Runs one container action; ``ran`` lists the commands that reached the guest."""

    def __init__(self, monkeypatch, **variables):
        self.variables = variables
        self.ran: list[str] = []
        self.failing: set[str] = set()
        self.on_command = None
        self.events: list = []
        self.resolver = VariableResolver()
        self.executor = ActionExecutor(execution_context=variables, experiment_run_id='run')
        self.executor.clock.probe = AsyncMock(return_value=None)
        self.executor.simple_actions.execute_command = self._command
        monkeypatch.setattr(flow_control, 'emit_action', lambda _run, event, _id: self.events.append(event))

    async def _command(self, action, *_):
        self.ran.append(action.command)
        if self.on_command:
            self.on_command(action.command, self.executor.simple_actions.execution_context)
        failed = action.command in self.failing
        return ActionResult(success=not failed, message='broken' if failed else '')

    async def run(self, action, items_map=None) -> ActionResult:
        return await self.executor.execute_action(
            action,
            parent_event_id='top',
            event_emitter=EventManager('run', items_map),
            variable_resolver=self.resolver,
        )


@pytest.fixture
def playbook(monkeypatch):
    return lambda **variables: Playbook(monkeypatch, **variables)


@pytest.mark.asyncio
class TestLoop:
    async def test_times_provides_index_and_total(self, playbook):
        run = playbook()
        result = await run.run(LoopAction(times=3, actions=[cmd('{{index}}/{{total}}')]))
        assert result.success
        assert run.ran == ['0/3', '1/3', '2/3']
        assert result.data == {'iterations': 3, 'actions_executed': 3}

    @pytest.mark.parametrize(
        ('items', 'expected'),
        [
            (['a', 'b'], ['a', 'b']),
            ('{{files}}', ['x', 'y']),
            ('{{name}}', ['one']),
            ('{{number}}', ['5']),
            ('plain', ['plain']),
            ([], []),
        ],
    )
    async def test_items(self, playbook, items, expected):
        run = playbook(files='["x", "y"]', name='one', number='5')
        assert (await run.run(LoopAction(items=items, actions=[cmd('{{item}}')]))).success
        assert run.ran == expected

    async def test_item_var_renames_the_item(self, playbook):
        run = playbook()
        await run.run(LoopAction(items=['a'], item_var='file', actions=[cmd('{{file}}')]))
        assert run.ran == ['a']

    async def test_a_failure_ends_the_loop_and_reports_how_far_it_got(self, playbook):
        run = playbook()
        run.failing = {'b1'}
        result = await run.run(LoopAction(times=3, actions=[cmd('a{{index}}'), cmd('b{{index}}'), cmd('c')]))
        assert not result.success
        assert 'broken' in result.message
        assert run.ran == ['a0', 'b0', 'c', 'a1', 'b1']
        assert result.data['iterations'] == 1
        assert result.data['total_iterations'] == 3
        assert result.data['actions_executed'] == 5

    async def test_continue_skips_only_the_rest_of_the_iteration(self, playbook):
        run = playbook()
        skip = ContinueAction(condition=VariableCondition(variable='index', equals=1))
        result = await run.run(LoopAction(times=3, actions=[cmd('a{{index}}'), skip, cmd('b{{index}}')]))
        assert result.success
        assert run.ran == ['a0', 'b0', 'a1', 'a2', 'b2']

    async def test_a_new_variable_is_kept_but_the_loop_variables_are_not(self, playbook):
        run = playbook()
        run.on_command = lambda _command, context: context.setdefault('captured', 'value')
        await run.run(LoopAction(items=['a'], actions=[cmd('x')]))
        assert run.variables == {'captured': 'value'}

    async def test_variables_are_kept_when_the_loop_fails(self, playbook):
        run = playbook()
        run.failing = {'x'}
        run.on_command = lambda _command, context: context.setdefault('captured', 'value')
        await run.run(LoopAction(times=1, actions=[cmd('x')]))
        assert run.variables['captured'] == 'value'

    async def test_a_nested_loop_restores_the_outer_index(self, playbook):
        run = playbook()
        inner = LoopAction(times=2, actions=[cmd('i{{index}}')])
        await run.run(LoopAction(times=2, actions=[inner, cmd('o{{index}}')]))
        assert run.ran == ['i0', 'i1', 'o0', 'i0', 'i1', 'o1']

    async def test_every_child_emits_start_and_complete_under_the_parent(self, playbook):
        run = playbook()
        await run.run(LoopAction(times=2, actions=[cmd('a'), cmd('b')]))
        assert len(run.events) == 8
        assert {event.parent_event_id for event in run.events} == {'top'}
        for start, complete in zip(run.events[::2], run.events[1::2], strict=True):
            assert start.action_id == complete.action_id
            assert complete.success

    @pytest.mark.parametrize('kind', ['loop', 'block'])
    async def test_nested_containers_never_share_an_event_id(self, playbook, monkeypatch, kind):
        def container(*actions):
            return LoopAction(times=1, actions=list(actions)) if kind == 'loop' else BlockAction(actions=list(actions))

        FakeClock(monkeypatch)  # everything happens within one millisecond
        run = playbook()
        await run.run(container(container(cmd('a')), container(cmd('b'))))
        assert run.ran == ['a', 'b']
        ids = Counter(event.action_id for event in run.events)
        assert list(ids.values()) == [2] * 4  # start and complete of two containers and two commands

    async def test_children_do_not_claim_the_playbook_item_at_their_own_index(self, playbook):
        run = playbook()
        await run.run(LoopAction(times=1, actions=[cmd('a')]), items_map={0: 'item-of-the-first-action'})
        assert [event.playbook_item_id for event in run.events] == [None, None]


@pytest.mark.asyncio
class TestVariablesOfALoop:
    @staticmethod
    def counting(run, *names):
        """Every command sets these variables to the number of commands so far."""

        def capture(_command, context):
            context.update(dict.fromkeys(names, len(run.ran)))

        run.on_command = capture

    async def test_the_last_value_is_kept(self, playbook):
        run = playbook(before='old')
        self.counting(run, 'captured', 'before')
        await run.run(LoopAction(times=3, actions=[cmd('x')]))
        assert run.variables == {'captured': 3, 'before': 3}

    async def test_each_iteration_sees_the_value_of_the_one_before(self, playbook):
        run = playbook(count=0)
        self.counting(run, 'count')
        await run.run(LoopAction(times=3, actions=[cmd('{{count}}')]))
        assert run.ran == ['0', '1', '2']

    async def test_a_value_set_in_a_nested_loop_reaches_the_outside(self, playbook):
        run = playbook()
        self.counting(run, 'captured')
        block = BlockAction(actions=[LoopAction(times=2, actions=[cmd('x')])])
        await run.run(LoopAction(times=2, actions=[block, cmd('seen {{captured}}')]))
        assert run.ran == ['x', 'x', 'seen 2', 'x', 'x', 'seen 5']
        assert run.variables == {'captured': 6}

    @pytest.mark.parametrize('ending', ['failure', 'stop'])
    async def test_the_last_value_is_kept_when_the_loop_ends_early(self, playbook, ending):
        run = playbook(before='old')
        self.counting(run, 'before')
        run.failing = {'b1'} if ending == 'failure' else set()
        stop = StopAction(condition=VariableCondition(variable='index', equals=1))
        await run.run(LoopAction(times=3, actions=[cmd('a{{index}}'), cmd('b{{index}}'), stop]))
        assert run.variables == {'before': 4}

    @pytest.mark.parametrize('outer', [{}, {'index': 'mine', 'total': 'mine', 'item': 'mine', 'file': 'mine'}])
    @pytest.mark.parametrize('ending', ['success', 'failure', 'stop'])
    async def test_the_names_of_the_loop_do_not_leave_it(self, playbook, outer, ending):
        run = playbook(**outer)
        run.failing = {'b'} if ending == 'failure' else set()
        inner = LoopAction(items=['b'], item_var='file', actions=[cmd('{{file}}')])
        last = StopAction() if ending == 'stop' else cmd('c')
        await run.run(LoopAction(items=['a'], actions=[cmd('{{item}}'), inner, last]))
        assert run.ran[:2] == ['a', 'b']
        assert run.variables == outer

    async def test_a_nested_loop_restores_the_names_of_the_outer_one(self, playbook):
        run = playbook()
        inner = LoopAction(items=['x', 'y', 'z'], actions=[cmd('{{item}}{{index}}/{{total}}')])
        await run.run(LoopAction(items=['a', 'b'], actions=[inner, cmd('{{item}}{{index}}/{{total}}')]))
        assert run.ran == ['x0/3', 'y1/3', 'z2/3', 'a0/2', 'x0/3', 'y1/3', 'z2/3', 'b1/2']

    @pytest.mark.parametrize('ending', ['success', 'failure'])
    async def test_playbook_variables_do_not_hide_the_names_of_the_loop(self, playbook, ending):
        """Playbook variables are also in the registry of the resolver, as in a real run."""
        registry = VariableRegistry.from_dict({'item': 'mine', 'index': 'mine', 'total': 'mine', 'other': 'kept'})
        run = playbook(**registry.to_execution_context())
        run.resolver = VariableResolver(registry)
        run.failing = {'y1/2'} if ending == 'failure' else set()
        inner = LoopAction(items=['x', 'y'], actions=[cmd('{{item}}{{index}}/{{total}}')])
        await run.run(LoopAction(items=['a'], actions=[cmd('{{item}}{{index}}/{{total}} {{other}}'), inner]))
        assert run.ran == ['a0/1 kept', 'x0/2', 'y1/2']
        await run.run(cmd('{{item}} {{index}} {{total}}'))
        assert run.ran[-1] == 'mine mine mine'
        assert set(registry.variables) == {'item', 'index', 'total', 'other'}

    async def test_a_loop_over_times_leaves_item_to_the_playbook(self, playbook):
        run = playbook()
        self.counting(run, 'item')
        await run.run(LoopAction(times=2, actions=[cmd('x')]))
        assert run.variables == {'item': 2}

    async def test_a_condition_after_the_loop_reads_the_last_value(self, playbook):
        run = playbook()
        self.counting(run, 'count')
        await run.run(LoopAction(times=3, actions=[cmd('x')]))
        result = await run.run(StopAction(condition=VariableCondition(variable='count', equals=3)))
        assert result.data['should_stop'] is True

    async def test_the_guest_timezone_read_in_the_loop_is_visible_there(self, playbook):
        """The clock writes into the context it was created with; the loop used to work on a copy."""
        run = playbook()
        seen = []
        run.on_command = lambda _command, context: seen.append(context.get('offset'))
        run.executor.clock.probe = AsyncMock(
            side_effect=lambda *_a, **_k: run.executor.clock.execution_context.update(offset='+02:00')
        )
        await run.run(LoopAction(times=1, actions=[cmd('x')]))
        assert seen == ['+02:00']

    async def test_a_playbook_without_variables_keeps_them_too(self):
        """Without a context the executors each made their own."""
        executor = ActionExecutor()
        assert executor.flow_control.execution_context is executor.execution_context
        assert executor.simple_actions.execution_context is executor.execution_context


@pytest.mark.asyncio
class TestStopInsideAContainer:
    WHEN_HALT = StopAction(condition=VariableCondition(variable='halt', equals='yes'))

    @pytest.mark.parametrize(
        ('container', 'ran'),
        [
            (lambda *a: LoopAction(times=3, actions=list(a)), ['a']),
            (lambda *a: LoopAction(items=['x', 'y'], actions=list(a)), ['a']),
            (lambda *a: BlockAction(actions=list(a)), ['a']),
            (lambda *a: LoopAction(times=3, actions=[BlockAction(actions=list(a)), cmd('later')]), ['a']),
            (lambda *a: BlockAction(actions=[LoopAction(times=3, actions=list(a)), cmd('later')]), ['a']),
            (
                lambda *a: LoopAction(times=3, actions=[cmd('o'), LoopAction(times=3, actions=list(a)), cmd('later')]),
                ['o', 'a'],
            ),
        ],
        ids=['loop', 'items', 'block', 'block in loop', 'loop in block', 'loop in loop'],
    )
    async def test_it_ends_every_container_and_tells_the_controller(self, playbook, container, ran):
        run = playbook(halt='yes')
        result = await run.run(container(cmd('a'), self.WHEN_HALT, cmd('b')))
        assert result.success
        assert run.ran == ran
        assert result.data['should_stop'] is True

    async def test_a_condition_that_is_not_met_changes_nothing(self, playbook):
        run = playbook(halt='no')
        result = await run.run(LoopAction(times=2, actions=[self.WHEN_HALT, cmd('a')]))
        assert run.ran == ['a', 'a']
        assert result.data == {'iterations': 2, 'actions_executed': 4}

    async def test_the_iteration_that_stopped_is_not_a_completed_one(self, playbook):
        run = playbook()
        stop = StopAction(condition=VariableCondition(variable='index', equals=2))
        result = await run.run(LoopAction(times=5, actions=[cmd('a'), stop]))
        assert result.data == {'iterations': 2, 'total_iterations': 5, 'actions_executed': 6, 'should_stop': True}

    async def test_continue_in_a_block_stays_in_that_block(self, playbook):
        run = playbook()
        block = BlockAction(actions=[ContinueAction(), cmd('skipped')])
        await run.run(LoopAction(times=2, actions=[block, cmd('a')]))
        assert run.ran == ['a', 'a']


@pytest.mark.asyncio
class TestBlock:
    async def test_runs_every_action(self, playbook):
        run = playbook()
        result = await run.run(BlockAction(actions=[cmd('a'), cmd('b')]))
        assert result.success
        assert run.ran == ['a', 'b']
        assert result.data == {'actions_executed': 2}

    async def test_a_failure_ends_the_block(self, playbook):
        run = playbook()
        run.failing = {'b'}
        result = await run.run(BlockAction(actions=[cmd('a'), cmd('b'), cmd('c')]))
        assert not result.success
        assert run.ran == ['a', 'b']
        assert result.data == {'actions_executed': 2}

    async def test_continue_skips_the_rest(self, playbook):
        run = playbook()
        result = await run.run(BlockAction(actions=[cmd('a'), ContinueAction(), cmd('b')]))
        assert result.success
        assert run.ran == ['a']

    @pytest.mark.parametrize(('met', 'ran'), [(True, ['a']), (False, [])])
    async def test_when_decides_whether_it_runs(self, playbook, met, ran):
        run = playbook()
        run.executor.target_resolution.get_current_screenshot_with_path = AsyncMock(return_value=('png', '/s.png'))
        run.executor.flow_control.condition_checker = run.executor.machines[None].condition_checker = SimpleNamespace(
            check_conditions=AsyncMock(return_value=met)
        )
        when = [ExistsCondition(text='OK')]
        result = await run.run(BlockAction(actions=[cmd('a')], when=when))
        assert result.success
        assert run.ran == ran
        assert bool(result.data.get('skipped')) is not met
        assert result.data['screenshot_path'] == '/s.png'

    async def test_delay_is_between_the_actions_only(self, playbook, monkeypatch):
        run = playbook()
        clock = FakeClock(monkeypatch)
        await run.run(BlockAction(actions=[cmd('a'), cmd('b'), cmd('c')], delay=2))
        assert clock.sleeps == [2, 2]


class FakeClock:
    """Replaces time, sleep and wait_for in flow_control. A call that never returns uses up its budget."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        self.sleeps: list[float] = []
        self.budgets: list[float] = []
        monkeypatch.setattr(flow_control, 'time', SimpleNamespace(time=lambda: self.now))
        monkeypatch.setattr(flow_control, 'asyncio', SimpleNamespace(sleep=self._sleep, wait_for=self._wait_for))

    async def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)

    async def _wait_for(self, awaitable, timeout):
        self.budgets.append(timeout)
        task = asyncio.ensure_future(awaitable)
        for _ in range(5):
            if task.done():
                return task.result()
            await asyncio.sleep(0)
        task.cancel()
        self.now += timeout
        raise TimeoutError


async def hang(*_args, **_kwargs):
    await asyncio.Event().wait()


class Screen:
    """wait_until against a scripted guest: ``visible`` maps a target text to when it appears."""

    def __init__(self, monkeypatch, **visible):
        self.clock = FakeClock(monkeypatch)
        self.visible = visible
        self.frames = 0
        self.searches: list[str] = []
        self.executor = ActionExecutor(execution_context={})
        self.executor.clock.probe = AsyncMock(return_value=None)
        self.resolution = self.executor.target_resolution
        self.resolution.get_current_screenshot_with_path = self._screenshot
        resolver = SimpleNamespace(resolve_target=self._resolve, describe_near_miss=lambda: '. Most similar: 81%')
        self.resolution.target_resolver = self.executor.machines[None].target_resolver = resolver

    async def _screenshot(self, action_context=None):
        self.frames += 1
        return f'frame{self.frames}', f'/{self.frames}.png'

    async def _resolve(self, target, _frame):
        self.searches.append(target.text)
        appears = self.visible.get(target.text)
        return SimpleNamespace(x=1, y=1) if appears is not None and self.clock.now >= 1000 + appears else None

    async def wait(self, condition, **options) -> ActionResult:
        options = {'timeout': 10, 'check_interval': 3, 'initial_delay': 0, **options}
        action = WaitUntilAction(condition=condition, **options)
        return await asyncio.wait_for(self.executor.flow_control.execute_wait_until(action), 10)


@pytest.fixture
def screen(monkeypatch):
    executor_screens = []

    def make(**visible):
        executor_screens.append(Screen(monkeypatch, **visible))
        executor_screens[-1].resolution.cache_match = lambda *_a, **_k: None
        return executor_screens[-1]

    return make


def exists(text):
    return WaitCondition(exists=Target(text=text))


def missing(text):
    return WaitCondition(not_exists=Target(text=text))


@pytest.mark.asyncio
class TestWaitUntil:
    async def test_met_at_the_first_check(self, screen):
        view = screen(OK=0)
        result = await view.wait(exists('OK'))
        assert result.success
        assert view.clock.sleeps == []
        assert result.data == {'screenshot_path': '/1.png'}

    async def test_checks_at_the_interval_until_it_appears(self, screen):
        view = screen(OK=5)
        result = await view.wait(exists('OK'))
        assert result.success
        assert view.clock.sleeps == [3, 3]
        assert result.execution_time == 6

    async def test_times_out_with_the_last_screenshot(self, screen):
        view = screen()
        result = await view.wait(exists('OK'))
        assert not result.success
        assert 'Timeout' in result.message and result.message.endswith('Most similar: 81%')
        assert view.clock.sleeps == [3, 3, 3, 1]  # the last one is cut to what is left
        assert result.data == {'screenshot_path': '/5.png'}

    async def test_the_initial_delay_does_not_count_towards_the_timeout(self, screen):
        view = screen(OK=14)
        result = await view.wait(exists('OK'), initial_delay=5)
        assert result.success
        assert view.clock.sleeps[0] == 5
        assert result.execution_time == 9

    async def test_a_hanging_screenshot_ends_at_the_timeout(self, screen):
        view = screen(OK=0)
        view.resolution.get_current_screenshot_with_path = hang
        result = await view.wait(exists('OK'))
        assert not result.success
        assert view.clock.budgets == [10]
        assert result.data is None

    async def test_a_hanging_search_ends_at_the_timeout(self, screen):
        view = screen()
        view.resolution.target_resolver.resolve_target = hang
        result = await view.wait(exists('OK'))
        assert not result.success
        assert view.clock.now == 1010

    async def test_a_search_error_counts_as_not_met(self, screen):
        view = screen()
        view.resolution.target_resolver.resolve_target = AsyncMock(side_effect=RuntimeError('cv server'))
        assert not (await view.wait(exists('OK'))).success

    @pytest.mark.parametrize(
        ('condition', 'met'),
        [
            (exists('yes'), True),
            (exists('no'), False),
            (missing('yes'), False),
            (missing('no'), True),
            (WaitCondition(all=[exists('yes'), missing('no')]), True),
            (WaitCondition(all=[exists('yes'), exists('no')]), False),
            (WaitCondition(any=[exists('no'), exists('yes')]), True),
            (WaitCondition(any=[exists('no'), missing('yes')]), False),
            (WaitCondition(negate=exists('no')), True),
            (WaitCondition(negate=WaitCondition(all=[exists('yes'), missing('no')])), False),
        ],
    )
    async def test_condition_tree(self, screen, condition, met):
        view = screen(yes=0)
        assert (await view.wait(condition)).success is met

    @pytest.mark.parametrize(
        ('condition', 'met'),
        [
            (WaitCondition(negate=exists('Error')), False),
            (missing('Error'), False),
            (WaitCondition(any=[exists('Error'), exists('yes')]), True),
            (WaitCondition(negate=WaitCondition(any=[exists('Error'), exists('no')])), False),
        ],
    )
    async def test_a_failed_search_is_neither_present_nor_absent(self, screen, condition, met):
        view = screen(yes=0)

        async def resolve(target, frame):
            if target.text == 'Error':
                raise TargetResolutionError('cv server')
            return await view._resolve(target, frame)

        view.resolution.target_resolver.resolve_target = resolve
        assert (await view.wait(condition)).success is met

    async def test_searches_again_after_a_failed_search_although_nothing_changed(self, screen, monkeypatch):
        monkeypatch.setattr(flow_control, 'calculate_pixel_change', lambda *_: 0.0)
        view = screen()
        view.resolution.target_resolver.resolve_target = AsyncMock(
            side_effect=[TargetResolutionError('cv server busy'), SimpleNamespace(x=1, y=1)]
        )
        skip = SkipOptions(pixel_change=PixelChangeConstraint(below=5.0))
        assert (await view.wait(exists('OK'), skip=skip)).success

    async def test_all_and_any_stop_searching_once_decided(self, screen):
        view = screen(yes=0)
        await view.wait(WaitCondition(any=[exists('yes'), exists('later')]))
        assert view.searches == ['yes']

    def _changes(self, monkeypatch, *percent):
        changes = iter(percent)
        monkeypatch.setattr(flow_control, 'calculate_pixel_change', lambda _old, _new: next(changes, 0.0))

    async def test_no_search_while_the_screen_is_changing(self, screen, monkeypatch):
        self._changes(monkeypatch, 50.0, 40.0, 0.1)
        view = screen(OK=5)
        skip = SkipOptions(pixel_change=PixelChangeConstraint(above=1.0))
        result = await view.wait(exists('OK'), skip=skip)
        assert result.success
        # first frame has nothing to compare with; frames 2 and 3 changed too much
        assert view.frames == 4
        assert view.searches == ['OK', 'OK']

    async def test_once_does_not_measure_again_but_continuous_does(self, screen, monkeypatch):
        found_after = {}
        for strategy in ('once', 'continuous'):
            self._changes(monkeypatch, 0.0, 50.0, 0.0)
            view = screen(OK=6)
            skip = SkipOptions(pixel_change=PixelChangeConstraint(above=1.0, strategy=strategy))
            found_after[strategy] = (await view.wait(exists('OK'), skip=skip)).execution_time
        assert found_after == {'once': 6, 'continuous': 9}

    async def test_a_settled_screen_is_photographed_again_after_idle(self, screen, monkeypatch):
        self._changes(monkeypatch, 0.0)
        view = screen(OK=5)
        skip = SkipOptions(pixel_change=PixelChangeConstraint(above=1.0, idle=2))
        result = await view.wait(exists('OK'), skip=skip)
        assert result.success
        assert view.clock.sleeps == [3, 2]
        assert result.data == {'screenshot_path': '/3.png'}

    async def test_a_skipped_check_waits_at_least_the_minimum_interval(self, screen, monkeypatch):
        self._changes(monkeypatch, 50.0, 0.0)
        view = screen(OK=0.4)
        skip = SkipOptions(pixel_change=PixelChangeConstraint(above=1.0))
        result = await view.wait(exists('OK'), skip=skip, check_interval=0)
        assert result.success
        assert view.clock.sleeps == [flow_control.MIN_PIXEL_POLL_INTERVAL]


class TestStopAndContinue:
    @pytest.mark.parametrize(
        ('condition', 'met'),
        [
            ({'equals': 'abc'}, True),
            ({'equals': 'ABC'}, False),
            ({'contains': 'b'}, True),
            ({'contains': 'x'}, False),
            ({'matches': '^a.c$'}, True),
            ({'matches': '^b'}, False),
            ({'is_empty': False}, True),
            ({'is_empty': True}, False),
        ],
    )
    def test_text_operators(self, playbook, condition, met):
        control = playbook(value='abc').executor.flow_control
        assert control._evaluate_variable_condition(VariableCondition(variable='value', **condition)) is met

    @pytest.mark.parametrize('value', [5, '5', 5.0])
    @pytest.mark.parametrize(
        ('condition', 'met'),
        [
            ({'greater_than': 4}, True),
            ({'greater_than': 5}, False),
            ({'less_than': 6}, True),
            ({'less_than': 5}, False),
        ],
    )
    def test_number_operators_accept_numeric_text(self, playbook, value, condition, met):
        control = playbook(value=value).executor.flow_control
        assert control._evaluate_variable_condition(VariableCondition(variable='value', **condition)) is met

    @pytest.mark.parametrize('value', [None, '', '  '])
    def test_empty_values(self, playbook, value):
        control = playbook(value=value).executor.flow_control
        assert control._evaluate_variable_condition(VariableCondition(variable='value', is_empty=True))

    @pytest.mark.parametrize(('action', 'flag'), [(StopAction, 'should_stop'), (ContinueAction, 'should_continue')])
    @pytest.mark.asyncio
    async def test_signal(self, playbook, action, flag):
        run = playbook(value='1')
        always = await run.run(action())
        met = await run.run(action(condition=VariableCondition(variable='value', equals='1')))
        not_met = await run.run(action(condition=VariableCondition(variable='value', equals='2')))
        assert [r.success for r in (always, met, not_met)] == [True] * 3
        assert [r.data[flag] for r in (always, met, not_met)] == [True, True, False]

    @pytest.mark.parametrize('action', [StopAction, ContinueAction])
    @pytest.mark.parametrize('condition', [{'variable': 'unknown', 'equals': 1}, {'variable': 'text', 'less_than': 1}])
    @pytest.mark.asyncio
    async def test_a_condition_that_cannot_be_evaluated_fails(self, playbook, action, condition):
        result = await playbook(text='abc').run(action(condition=VariableCondition(**condition)))
        assert not result.success
        assert 'condition evaluation failed' in result.message
