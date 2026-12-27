"""A drawn 1920x1080 desktop with widgets at known places, for the record -> replay benchmark and its tests.

Nothing comes from a real screenshot, so it can be published.
"""

from dataclasses import dataclass, field

import cv2
import numpy as np

WIDTH, HEIGHT = 1920, 1080


@dataclass
class Ui:
    screen: np.ndarray
    widgets: dict[str, tuple[int, int, int, int]] = field(default_factory=dict)  # name: left, top, right, bottom

    def png(self) -> bytes:
        return cv2.imencode('.png', self.screen)[1].tobytes()


def _text(screen: np.ndarray, text: str, place: tuple[int, int], color=(40, 40, 40), size: float = 0.5) -> None:
    cv2.putText(screen, text, place, cv2.FONT_HERSHEY_SIMPLEX, size, color, 1, cv2.LINE_AA)


def _glyph(screen: np.ndarray, box: tuple[int, int, int, int], number: int) -> None:
    """A small icon that differs with *number*."""
    left, top, right, bottom = box
    color = [int(c) for c in np.random.default_rng(number).integers(60, 240, 3)]
    x, y, r = (left + right) // 2, (top + bottom) // 2, (right - left) // 2 - 4
    if number % 3 == 0:
        cv2.circle(screen, (x, y), r, color, -1, cv2.LINE_AA)
    elif number % 3 == 1:
        cv2.rectangle(screen, (x - r, y - r), (x + r, y + r), color, -1)
    else:
        cv2.fillPoly(screen, [np.array([(x, y - r), (x + r, y + r), (x - r, y + r)])], color, cv2.LINE_AA)
    cv2.line(screen, (x - r + 3, y + number % 7 - 3), (x + r - 3, y - number % 5), (250, 250, 250), 2, cv2.LINE_AA)


def draw(window: tuple[int, int] = (420, 160), clock: str = '10:42', scrolled: int = 0) -> Ui:
    """The desktop with its window at *window* and its list *scrolled* by some rows. Same arguments, same picture."""
    x, y = np.meshgrid(np.linspace(0, 1, WIDTH), np.linspace(0, 1, HEIGHT))
    ui = Ui(np.dstack([110 + 50 * x, 80 + 40 * y, 50 + 40 * x * y]).astype(np.uint8))
    screen = ui.screen

    cv2.rectangle(screen, (0, HEIGHT - 48), (WIDTH, HEIGHT), (38, 34, 32), -1)
    taskbar = {'start button': 4, 'pinned app 1': 60, 'pinned app 2': 110, 'pinned app 3': 160}
    taskbar |= {'tray arrow': 1690, 'tray network': 1730, 'tray volume': 1770, 'notifications': 1882}
    for number, (name, left) in enumerate(taskbar.items()):
        ui.widgets[name] = (left, HEIGHT - 42, left + 36, HEIGHT - 6)
        _glyph(screen, ui.widgets[name], number)
    _text(screen, clock, (1815, HEIGHT - 18), (240, 240, 240))
    for number in range(5):
        ui.widgets[f'desktop icon {number + 1}'] = box = (12, 14 + number * 96, 60, 62 + number * 96)
        _glyph(screen, box, 20 + number)
        _text(screen, f'Item {number + 1}', (12, 80 + number * 96), (245, 245, 245), 0.4)

    left, top = window
    cv2.rectangle(screen, (left, top), (left + 1100, top + 700), (246, 246, 246), -1)
    cv2.rectangle(screen, (left, top), (left + 1100, top + 34), (222, 214, 208), -1)
    _text(screen, 'Case manager', (left + 14, top + 22))
    ui.widgets['close window'] = box = (left + 1060, top + 4, left + 1090, top + 30)
    cv2.line(screen, (box[0] + 9, box[1] + 7), (box[2] - 9, box[3] - 7), (30, 30, 30), 2)
    cv2.line(screen, (box[0] + 9, box[3] - 7), (box[2] - 9, box[1] + 7), (30, 30, 30), 2)
    for number, name in enumerate(('New Case', 'Open Case', 'Open Recent', 'Close')):
        ui.widgets[name] = box = (left + 20 + number * 130, top + 50, left + 136 + number * 130, top + 82)
        cv2.rectangle(screen, box[:2], box[2:], (200, 200, 200), 1)
        cv2.rectangle(screen, (box[0] + 6, box[1] + 9), (box[0] + 22, box[1] + 23), (70, 170, 245), -1)
        _text(screen, name, (box[0] + 28, box[1] + 21), size=0.42)
    for row in range(10):
        line = top + 130 + row * 44
        file = row + scrolled
        ui.widgets[f'checkbox {file + 1}'] = box = (left + 30, line, left + 48, line + 18)
        cv2.rectangle(screen, box[:2], box[2:], (90, 90, 90), 1)
        _text(screen, f'Evidence file {file * 37 + 11}.raw', (left + 64, line + 14))
        # Empty cells, all alike
        ui.widgets[f'cell {row + 1}'] = box = (left + 700, line - 6, left + 860, line + 24)
        cv2.rectangle(screen, box[:2], box[2:], (205, 205, 205), 1)
    for number, name in enumerate(('OK', 'Cancel', 'Apply')):
        ui.widgets[name] = box = (left + 780 + number * 104, top + 650, left + 874 + number * 104, top + 680)
        cv2.rectangle(screen, box[:2], box[2:], (225, 225, 225), -1)
        cv2.rectangle(screen, box[:2], box[2:], (150, 150, 150), 1)
        _text(screen, name, (box[0] + 26, box[1] + 20))
    return ui
