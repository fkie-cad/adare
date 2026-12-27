"""Read the input events that QEMU traces as what a person did: clicks, drags, scrolling, text and keys."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from adare.backend.experiment.execution.qemu_host_gui_executor import PYAUTOGUI_TO_QCODE, SHIFT_MAP

#: Pointer positions are 0..32767 over the whole screen, whatever its resolution
_FULL = 32767
#: Two clicks closer than this are a double click (seconds)
_DOUBLE = 0.5
#: Wheel steps closer than this are one scroll (seconds)
_SCROLL_PAUSE = 1.5
#: Pointer motion with the button down that makes a drag (share of the width and the height)
_DRAG_X, _DRAG_Y = 0.005, 0.009

_LINE = re.compile(
    r'^(?:(?P<iso>\d{4}-\d\d-\d\dT[\d:.]+)Z |\d+@(?P<epoch>\d+\.\d+):)?input_event_(?:'
    r'abs con -?\d+, axis (?P<axis>[xy]), value 0x(?P<value>[0-9a-f]+)'
    r'|btn con -?\d+, button (?P<button>[\w-]+), down (?P<pressed>[01])'
    r'|key_(?:qcode con -?\d+, key qcode (?P<qcode>\w+)|number con -?\d+, key number 0x[0-9a-f]+ \[(?P<named>\w+)\])'
    r', down (?P<down>[01]))'
)

_KEY_NAMES = {qcode: name for name, qcode in reversed(PYAUTOGUI_TO_QCODE.items()) if name != ' '}
_KEY_NAMES |= {'spc': 'space', 'ctrl_r': 'ctrl', 'shift_r': 'shift', 'meta_r': 'super', 'meta_l': 'super'}
_KEY_NAMES |= {f'kp_{digit}': str(digit) for digit in range(10)}
_SHIFTED = {base: shifted for shifted, base in SHIFT_MAP.items()}
#: ``alt_r`` stays apart: it is AltGr on many keyboards
_MODIFIERS = ('ctrl', 'alt', 'alt_r', 'super', 'shift')

Point = tuple[float, float]


@dataclass(frozen=True)
class InputEvent:
    at: float  # seconds since 1970, on the clock of the host
    kind: str  # 'x' or 'y' (pointer), 'button', 'key'
    name: str = ''  # of the button or key
    value: int = 0  # position, or 1 for pressed and 0 for released


def read_event(line: str, now: float = 0.0) -> InputEvent | None:
    """The event of one trace line, or None for any other line. *now* is for logs without timestamps."""
    match = _LINE.match(line)
    if not match:
        return None
    at = now
    if match['iso']:
        at = datetime.fromisoformat(match['iso'] + '+00:00').timestamp()
    elif match['epoch']:
        at = float(match['epoch'])
    if match['axis']:
        return InputEvent(at, match['axis'], value=int(match['value'], 16))
    if match['button']:
        return InputEvent(at, 'button', match['button'], int(match['pressed']))
    return InputEvent(at, 'key', match['qcode'] or match['named'], int(match['down']))


@dataclass
class Gesture:
    """One thing that a person did."""

    kind: str  # 'click', 'double', 'drag', 'scroll', 'type', 'key'
    started: float
    ended: float
    point: Point = (0.0, 0.0)  # share of the screen, 0..1
    to: Point = (0.0, 0.0)  # end of a drag
    button: str = 'left'
    text: str = ''  # typed text, key or combination, or direction of a scroll
    amount: int = 0
    notes: list[str] = field(default_factory=list)  # what a playbook cannot repeat


def _apart(a: Point, b: Point) -> bool:
    return abs(a[0] - b[0]) > _DRAG_X or abs(a[1] - b[1]) > _DRAG_Y


class GestureReader:
    """Collects events into gestures. The last gesture may still grow (more text, a second click)."""

    def __init__(self) -> None:
        self.gestures: list[Gesture] = []
        self._path: list[tuple[float, Point]] = []  # where the pointer was
        self._x = self._y = 0.0
        self._pressed: dict[str, tuple[float, Point]] = {}
        self._held: dict[str, bool] = {}  # modifier -> was it used with something
        self._caps = False

    def feed(self, events: Iterable[InputEvent]) -> None:
        for event in events:
            if event.kind == 'x':
                self._x = event.value / _FULL
            elif event.kind == 'y':
                self._y = event.value / _FULL
            elif event.kind == 'button':
                self._button(event)
            else:
                self._key(event)
            if event.kind in 'xy':
                self._path.append((event.at, (self._x, self._y)))

    def pointer(self, at: float) -> Point | None:
        """Where the pointer was at that time."""
        index = bisect_right(self._path, at, key=lambda entry: entry[0])
        return self._path[index - 1][1] if index else None

    # -- mouse --------------------------------------------------------------

    def _button(self, event: InputEvent) -> None:
        here = self._x, self._y
        if event.name.startswith('wheel-'):
            if event.value:
                self._scroll(event, here)
        elif event.value:
            self._pressed[event.name] = event.at, here
        elif event.name in self._pressed:
            started, start = self._pressed.pop(event.name)
            kind = 'drag' if _apart(start, here) else 'click'
            gesture = Gesture(
                kind, started, event.at, start, here, event.name, notes=self._mouse_notes(event.name, kind)
            )
            last = self.gestures[-1] if self.gestures else None
            if last and self._is_second_click(last, gesture):
                last.kind, last.ended = 'double', event.at
            else:
                self.gestures.append(gesture)

    def _mouse_notes(self, button: str, kind: str) -> list[str]:
        notes = []
        if self._held:
            keys = '+'.join(self._held)
            self._held = dict.fromkeys(self._held, True)
            notes.append(f'{keys} was held during the {kind}: a playbook {kind}s without it')
        if button not in ('left', 'right') or (kind == 'drag' and button != 'left'):
            notes.append(f'a {kind} with the {button} button is recorded as one with the left button')
        return notes

    @staticmethod
    def _is_second_click(last: Gesture, new: Gesture) -> bool:
        same = last.kind == new.kind == 'click' and last.button == new.button == 'left'
        return same and new.started - last.started <= _DOUBLE and not _apart(last.point, new.point)

    def _scroll(self, event: InputEvent, here: Point) -> None:
        direction = event.name.removeprefix('wheel-')
        last = self.gestures[-1] if self.gestures else None
        if last and (last.kind, last.text) == ('scroll', direction) and event.at - last.ended <= _SCROLL_PAUSE:
            last.amount, last.ended = last.amount + 1, event.at
            return
        notes = [] if direction in ('up', 'down') else [f'scrolling {direction} may not be repeated']
        self.gestures.append(Gesture('scroll', event.at, event.at, here, text=direction, amount=1, notes=notes))

    # -- keyboard -----------------------------------------------------------

    def _key(self, event: InputEvent) -> None:
        name = _KEY_NAMES.get(event.name, event.name)
        if name in _MODIFIERS:
            if event.value:
                self._held.setdefault(name, False)
            elif self._held.pop(name, True) is False:
                self._press(name, event.at)  # pressed alone, such as Super for the start menu
        elif event.value:
            if name == 'capslock':
                self._caps = not self._caps
                return
            self._held = dict.fromkeys(self._held, True)
            character = self._character(name)
            if character is None:
                self._press('+'.join([m for m in _MODIFIERS if m in self._held] + [name]), event.at)
            else:
                self._type(character, event.at)

    def _character(self, name: str) -> str | None:
        """What the key types, or None if it does something else."""
        if set(self._held) - {'shift'}:
            return None
        character = ' ' if name == 'space' else name
        if len(character) != 1:
            return None
        shift = 'shift' in self._held
        if character.isalpha():
            return character.upper() if shift != self._caps else character
        return _SHIFTED.get(character, character) if shift else character

    def _type(self, character: str, at: float) -> None:
        last = self.gestures[-1] if self.gestures else None
        if last and last.kind == 'type':
            last.text, last.ended = last.text + character, at
        else:
            self.gestures.append(Gesture('type', at, at, text=character))

    def _press(self, combo: str, at: float) -> None:
        last = self.gestures[-1] if self.gestures else None
        if combo == 'backspace' and last and last.kind == 'type':
            last.text, last.ended = last.text[:-1], at  # a typo: only the final text is typed
            if not last.text:
                self.gestures.pop()
            return
        self.gestures.append(Gesture('key', at, at, text=combo))
