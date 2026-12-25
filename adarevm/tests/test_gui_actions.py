"""Agent-side GUI actions against a fake pyautogui (no display, nothing is clicked)."""

import sys
from unittest.mock import MagicMock, call

import pytest

from adarevm.automation import gui


@pytest.fixture
def pyautogui(monkeypatch):
    fake = MagicMock()
    monkeypatch.setenv('ADARE_GUI_MODE', 'agent')
    monkeypatch.setitem(sys.modules, 'pyautogui', fake)
    return fake


ACTIONS = [
    (gui.click, (1, 2), [call.click(1, 2)], 'Clicked at (1, 2)'),
    (gui.right_click, (1, 2), [call.rightClick(1, 2)], 'Right clicked at (1, 2)'),
    (gui.double_click, (1, 2), [call.doubleClick(1, 2)], 'Double clicked at (1, 2)'),
    (gui.move_mouse, (1, 2), [call.moveTo(1, 2)], 'Moved to (1, 2)'),
    (gui.scroll, ('up', 3), [call.scroll(3)], 'Scrolled up by 3'),
    (gui.scroll, ('down', 3), [call.scroll(-3)], 'Scrolled down by 3'),
    (gui.keyboard_action, ('press', 'enter'), [call.press('enter')], 'Keyboard action press on enter'),
    (gui.keyboard_action, ('type', 'abc'), [call.typewrite('abc')], 'Keyboard action type on abc'),
    (gui.keyboard_action, ('hotkey', 'ctrl+c'), [call.hotkey('ctrl', 'c')], 'Keyboard action hotkey on ctrl+c'),
]


@pytest.mark.parametrize(('action', 'args', 'calls', 'message'), ACTIONS)
def test_action(pyautogui, action, args, calls, message):
    assert action(*args) == {'status': 'success', 'message': message}
    assert pyautogui.mock_calls == calls


def test_drag_starts_at_the_first_point(pyautogui):
    result = gui.drag(10, 20, 300, 400)
    assert result == {'status': 'success', 'message': 'Dragged from (10, 20) to (300, 400)'}
    assert pyautogui.mock_calls == [call.moveTo(10, 20), call.dragTo(300, 400, duration=0.5)]


@pytest.mark.parametrize(('action', 'args'), [(gui.keyboard_action, ('presss', 'a')), (gui.scroll, ('left', 3))])
def test_unknown_kinds_are_an_error(pyautogui, action, args):
    result = action(*args)
    assert result['status'] == 'error' and args[0] in result['message']
    assert not pyautogui.mock_calls


EVERY_ACTION = [*((action, args) for action, args, *_ in ACTIONS), (gui.drag, (1, 2, 3, 4))]


@pytest.mark.parametrize(('action', 'args'), EVERY_ACTION)
@pytest.mark.parametrize('mode', ['host', 'disabled'])
def test_nothing_happens_when_the_host_does_the_gui_work(pyautogui, monkeypatch, action, args, mode):
    monkeypatch.setenv('ADARE_GUI_MODE', mode)
    assert action(*args) == {'status': 'error', 'message': f'GUI automation disabled (ADARE_GUI_MODE={mode})'}
    assert not pyautogui.mock_calls


@pytest.mark.parametrize(('action', 'args'), EVERY_ACTION)
def test_missing_pyautogui_is_an_error_result(pyautogui, monkeypatch, action, args):
    monkeypatch.setitem(sys.modules, 'pyautogui', None)  # makes the import fail
    result = action(*args)
    assert result['status'] == 'error' and 'pyautogui is not available' in result['message']
