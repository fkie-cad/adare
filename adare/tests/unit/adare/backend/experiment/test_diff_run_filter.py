"""Diff mode keeps the visual actions, and the containers around them unchanged."""

import attrs
import pytest

from adare.backend.experiment.action_executor import ActionExecutor
from adare.backend.experiment.diff_run import filter_nested_actions
from adare.backend.experiment.variable_resolver import VariableResolver
from adare.types.playbook import (
    BlockAction,
    CommandAction,
    ExistsCondition,
    IdleAction,
    LoopAction,
    SaveVariableAction,
)
from adarelib.common.variables import VariableRegistry

pytestmark = pytest.mark.unit

IDLE = IdleAction(duration=1)
COMMAND = CommandAction(command='x')


@pytest.mark.parametrize(
    'container',
    [
        LoopAction(times=3, description='d', machine='m', actions=[COMMAND, IDLE]),
        LoopAction(items='{{files}}', item_var='file', actions=[COMMAND, IDLE]),
        LoopAction(items=['a', 'b'], actions=[COMMAND, IDLE]),
        BlockAction(when=[ExistsCondition(text='OK')], delay=2, description='d', machine='m', actions=[COMMAND, IDLE]),
    ],
    ids=['times', 'items template', 'items list', 'block'],
)
def test_a_container_keeps_everything_but_the_other_actions(container):
    assert filter_nested_actions([container]) == [attrs.evolve(container, actions=[IDLE])]
    assert container.actions == [COMMAND, IDLE]  # the playbook itself is not changed


def test_nested_containers_are_filtered_and_empty_ones_removed():
    empty = LoopAction(times=2, actions=[COMMAND, BlockAction(actions=[COMMAND])])
    nested = LoopAction(times=2, actions=[BlockAction(actions=[IDLE, SaveVariableAction(name='a', value=1)])])
    assert filter_nested_actions([empty, COMMAND, nested, IDLE]) == [
        LoopAction(times=2, actions=[BlockAction(actions=[IDLE])]),
        IDLE,
    ]


@pytest.mark.asyncio
async def test_a_loop_runs_as_diff_mode_runs_it():
    """Without a guest agent or a run id; the loop resolves the variables of its actions itself."""
    resolver = VariableResolver(VariableRegistry())
    executor = ActionExecutor(
        websocket_client=None,
        target_resolver=None,
        condition_checker=None,
        experiment_run_id=None,
        playbook=None,
        execution_context={},
    )
    loop = LoopAction(times=3, actions=[IdleAction(duration=0.001)])
    result = await executor.execute_action(loop, variable_resolver=resolver)
    assert (result.success, result.data) == (True, {'iterations': 3, 'actions_executed': 3})
