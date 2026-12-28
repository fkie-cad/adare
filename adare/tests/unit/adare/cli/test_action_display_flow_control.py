"""The text of a finished ``stop:`` / ``continue:`` says what it did to the playbook."""

import attrs
import pytest

from adare.frontend.terminal.action_display import get_action_display_info
from adare.types.actions import ContinueActionCompleteEvent, StopActionCompleteEvent, WaitUntilActionCompleteEvent
from adare.types.event_types import ActionType

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ('stopped', 'condition_met', 'expected'),
    [
        (True, None, 'unconditional stop - execution halted'),
        (True, True, 'stop condition met - execution halted'),
        (False, False, 'stop condition not met - continuing'),
        (False, None, 'stop action - continuing'),  # skipped by a when: condition
    ],
)
def test_stop(stopped, condition_met, expected):
    event = StopActionCompleteEvent('a1', condition_met=condition_met, stopped_execution=stopped, success=True)

    assert get_action_display_info(ActionType.STOP, attrs.asdict(event), is_complete=True) == expected


@pytest.mark.parametrize(
    ('skipped', 'condition_met', 'expected'),
    [
        (True, None, 'unconditional continue - skipping remaining actions'),
        (True, True, 'continue condition met - skipping remaining actions'),
        (False, False, 'continue condition not met - proceeding normally'),
        (False, None, 'continue action - proceeding normally'),
    ],
)
def test_continue(skipped, condition_met, expected):
    event = ContinueActionCompleteEvent('a1', condition_met=condition_met, skipped_remaining=skipped, success=True)

    assert get_action_display_info(ActionType.CONTINUE, attrs.asdict(event), is_complete=True) == expected


@pytest.mark.parametrize(
    ('waited_for', 'found', 'expected'),
    [
        ({'target_info': {'text': 'Save'}}, True, "wait until text 'Save' appears - done"),
        ({'condition': 'file_exists /tmp/a.txt'}, True, 'wait until file_exists /tmp/a.txt - done'),
        ({'condition': 'not process_running soffice'}, False, 'wait until not process_running soffice - failed'),
    ],
)
def test_wait_until(waited_for, found, expected):
    event = WaitUntilActionCompleteEvent('a1', found=found, success=found, **waited_for)

    assert get_action_display_info(ActionType.WAIT_UNTIL, attrs.asdict(event), is_complete=True) == expected
