"""A drawn desktop that reacts to input like a guest, and a person who works in it. For recorder tests.

Buttons light up under the pointer, a dialog needs time to load, a typed name ends up in the title and
an icon can be dragged into the window. ``Guest`` takes the input events that ADARE sends to QEMU;
``Person`` makes them the way people do: with a moving pointer, pauses and typos.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
from drawn_ui import HEIGHT, WIDTH, Ui, _glyph, _text, draw

FULL = 32767
BUTTONS = ('New Case', 'Open Case', 'Open Recent', 'Close', 'OK', 'Cancel', 'Apply')
SHIFTED = {'shift'}


@dataclass
class Guest:
    window: tuple[int, int] = (420, 160)
    clock: str = '10:42'
    loading: float = 2.0  # seconds that the dialog needs
    pointer: tuple[int, int] = (1000, 40)
    opened: float | None = None  # when "Open Case" was clicked
    typed: str = ''
    saved: str = ''
    dropped: bool = False
    clicks: list[str] = field(default_factory=list)
    _down: tuple[int, int] | None = None
    _held: set[str] = field(default_factory=set)

    @property
    def dialog(self) -> tuple[int, int, int, int]:
        left, top = self.window[0] + 330, self.window[1] + 230
        return left, top, left + 420, top + 200

    def _ready(self, at: float) -> bool:
        return self.opened is not None and at - self.opened >= self.loading

    def widgets(self, at: float) -> dict[str, tuple[int, int, int, int]]:
        found = draw(self.window, self.clock).widgets
        if self._ready(at):
            left, top, right, bottom = self.dialog
            found = {'field': (left + 30, top + 80, right - 30, top + 112)}
            found['Save case'] = (right - 140, bottom - 50, right - 30, bottom - 18)
        return found

    def _under(self, point: tuple[int, int], at: float) -> str:
        x, y = point
        boxes = self.widgets(at).items()
        return next(
            (name for name, (left, top, right, bottom) in boxes if left <= x <= right and top <= y <= bottom), ''
        )

    # -- input ---------------------------------------------------------------

    def input(self, events: list[dict], at: float) -> None:
        """Events as in QEMU's ``input-send-event``."""
        for event in events:
            data = event['data']
            if event['type'] == 'abs':
                x, y = self.pointer
                size = WIDTH if data['axis'] == 'x' else HEIGHT
                pixel = min(size - 1, round(data['value'] / FULL * size))
                self.pointer = (pixel, y) if data['axis'] == 'x' else (x, pixel)
            elif event['type'] == 'btn' and data['button'] == 'left':
                self._press(at) if data['down'] else self._release(at)
            elif event['type'] == 'key':
                self._key(data['key']['data'], data['down'])

    def _press(self, at: float) -> None:
        self._down = self.pointer

    def _release(self, at: float) -> None:
        start, self._down = self._down or self.pointer, None
        source, target = self._under(start, at), self._under(self.pointer, at)
        x, y = self.pointer
        left, top = self.window
        if source == 'desktop icon 2' and left < x < left + 1100 and top < y < top + 700:
            self.dropped = True
        elif source == target:
            self.clicks.append(target or f'nothing at {self.pointer}')
            if target == 'Open Case':
                self.opened = at
            elif target == 'Save case':
                self.saved, self.typed, self.opened = self.typed, '', None

    def _key(self, key: str, down: bool) -> None:
        if key == 'shift':
            (self._held.add if down else self._held.discard)(key)
        elif down and self.opened is not None and 'field' in self.clicks:
            if key == 'backspace':
                self.typed = self.typed[:-1]
            else:
                character = {'spc': ' ', 'minus': '-'}.get(key, key)
                self.typed += character.upper() if self._held else character

    # -- output --------------------------------------------------------------

    def render(self, at: float) -> np.ndarray:
        ui = draw(self.window, self.clock)
        screen, (left, top) = ui.screen, self.window
        if self.saved:
            _text(screen, f'Case: {self.saved}', (left + 200, top + 22), (20, 20, 160))
            cv2.rectangle(screen, (left + 560, top + 50), (left + 900, top + 82), (190, 230, 190), -1)
            _text(screen, f'Saved {self.saved}', (left + 575, top + 71))
        if self.dropped:
            _glyph(screen, (left + 940, top + 300, left + 988, top + 348), 21)
            _text(screen, 'Item 2 added', (left + 910, top + 370))
        if self.opened is not None:
            self._draw_dialog(screen, at)
        self._highlight(ui, at)
        return screen

    def _draw_dialog(self, screen: np.ndarray, at: float) -> None:
        left, top, right, bottom = self.dialog
        cv2.rectangle(screen, (left, top), (right, bottom), (252, 252, 252), -1)
        cv2.rectangle(screen, (left, top), (right, bottom), (120, 120, 120), 1)
        if not self._ready(at):
            _text(screen, 'Loading', (left + 170, top + 80))
            done = int((at - self.opened) / self.loading * 300)
            cv2.rectangle(screen, (left + 60, top + 100), (left + 60 + done, top + 116), (200, 130, 40), -1)
            return
        _text(screen, 'Name of the case', (left + 30, top + 60))
        for name, box in self.widgets(at).items():
            cv2.rectangle(screen, box[:2], box[2:], (130, 130, 130), 1)
            _text(screen, name if name != 'field' else self.typed, (box[0] + 10, box[1] + 21))

    def _highlight(self, ui: Ui, at: float) -> None:
        name = self._under(self.pointer, at)
        if name in BUTTONS or name == 'Save case':
            left, top, right, bottom = self.widgets(at)[name]
            part = ui.screen[top:bottom, left:right]
            part[:] = 255 - part  # as strong as in a menu
            part[..., 0] |= 90


class Person:
    """Works in a guest and leaves the folder that a recording would leave."""

    def __init__(self, guest: Guest, folder: Path, at: float = 1_800_000_000.0) -> None:
        self.guest, self.folder, self.at = guest, folder, at
        self.lines: list[str] = []
        self._looked = 0.0
        self._last: np.ndarray | None = None
        (folder / 'screens').mkdir(parents=True)
        self.wait(0.5)

    def wait(self, seconds: float) -> None:
        end = self.at + seconds
        while self.at < end - 1e-9:
            self.at += 0.02
            if self.at - self._looked >= 0.2:
                self._look()

    def _look(self) -> None:
        self._looked = self.at
        screen = self.guest.render(self.at)
        if self._last is None or not np.array_equal(screen, self._last):
            self._last = screen
            cv2.imwrite(str(self.folder / 'screens' / f'{self.at:.4f}_{self.at + 0.003:.4f}.png'), screen)

    def _send(self, kind: str, trace: str, **data) -> None:
        from datetime import UTC, datetime

        stamp = datetime.fromtimestamp(self.at, UTC).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        self.lines.append(f'{stamp} input_event_{trace}')
        self.guest.input([{'type': kind, 'data': data}], self.at)

    def move(self, x: int, y: int, seconds: float = 0.5) -> None:
        (from_x, from_y), steps = self.guest.pointer, max(2, int(seconds / 0.02))
        for step in range(1, steps + 1):
            to = (from_x + (x - from_x) * step / steps, from_y + (y - from_y) * step / steps)
            for axis, position, size in zip('xy', to, (WIDTH, HEIGHT), strict=True):
                value = round(position / size * FULL)
                self._send('abs', f'abs con -1, axis {axis}, value {value:#x}', axis=axis, value=value)
            self.wait(0.02)

    def button(self, down: bool, name: str = 'left') -> None:
        self._send('btn', f'btn con -1, button {name}, down {down:d}', button=name, down=down)

    def _point(self, widget: str) -> tuple[int, int]:
        left, top, right, bottom = self.guest.widgets(self.at)[widget]
        return left + (right - left) * 3 // 5, top + (bottom - top) * 2 // 5

    def click(self, widget: str) -> None:
        self.move(*self._point(widget))
        self.wait(0.25)
        self.button(True)
        self.wait(0.08)
        self.button(False)

    def drag(self, widget: str, x: int, y: int) -> None:
        self.move(*self._point(widget))
        self.wait(0.2)
        self.button(True)
        self.move(x, y, 0.8)
        self.button(False)

    def key(self, name: str) -> None:
        for down in (True, False):
            data = {'down': down, 'key': {'type': 'qcode', 'data': name}}
            self._send('key', f'key_qcode con -1, key qcode {name}, down {down:d}', **data)
            self.wait(0.06)

    def shift(self, name: str) -> None:
        for down in (True, False):
            data = {'down': down, 'key': {'type': 'qcode', 'data': 'shift'}}
            self._send('key', f'key_qcode con -1, key qcode shift, down {down:d}', **data)
            if down:
                self.key(name)

    def finish(self) -> Path:
        self.wait(1.0)
        (self.folder / 'inputs.log').write_text('\n'.join(self.lines) + '\n')
        (self.folder / 'recording.json').write_text(json.dumps({'ended': self.at}))
        return self.folder


def open_a_case(guest: Guest, folder: Path) -> Path:
    """The session of the tests: drag an icon in, open a case, name it with a typo and save it."""
    person = Person(guest, folder)
    person.drag('desktop icon 2', guest.window[0] + 600, guest.window[1] + 400)
    person.wait(1.5)
    person.click('Open Case')
    person.wait(4.0)  # loading, and thinking
    person.click('field')
    person.shift('c')
    for key in 'asr':
        person.key(key)
    person.key('backspace')
    for key in ('e', 'spc', '7'):
        person.key(key)
    person.wait(0.6)
    person.click('Save case')
    return person.finish()
