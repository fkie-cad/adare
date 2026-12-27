"""Drawn icons and screens with known positions, for the verified search.

Nothing here comes from a real screenshot, so it can be published. To compare searches on the
screenshots of your own runs, use ``scripts/icon_search_compare.py``.
"""

import cv2
import numpy as np

SIDE = 48


def _canvas(color: tuple[int, int, int] = (0, 0, 0)) -> np.ndarray:
    icon = np.zeros((SIDE, SIDE, 4), np.uint8)
    icon[:, :, :3] = color
    return icon


def folder(badge: str = '') -> np.ndarray:
    icon = _canvas()
    cv2.rectangle(icon, (4, 8), (22, 16), (40, 110, 220, 255), -1)
    cv2.rectangle(icon, (4, 13), (43, 40), (70, 170, 245, 255), -1)
    cv2.rectangle(icon, (8, 20), (39, 23), (235, 245, 250, 255), -1)
    if badge:
        cv2.circle(icon, (35, 34), 8, (60, 160, 60, 255), -1)
        lines = {
            'plus': [((30, 34), (40, 34)), ((35, 29), (35, 39))],
            'arrow': [((30, 38), (40, 31)), ((35, 30), (41, 30))],
        }
        for start, end in lines[badge]:
            cv2.line(icon, start, end, (15, 60, 15, 255), 2)
    return icon


def disc() -> np.ndarray:
    icon = _canvas()
    cv2.circle(icon, (24, 26), 20, (0, 0, 0, 70), -1)  # shadow
    cv2.circle(icon, (24, 23), 18, (30, 60, 200, 255), -1)
    cv2.circle(icon, (18, 17), 5, (250, 250, 250, 255), -1)
    cv2.line(icon, (13, 32), (34, 15), (10, 10, 10, 255), 3)
    return icon


def document() -> np.ndarray:
    icon = _canvas()
    cv2.rectangle(icon, (10, 3), (37, 44), (120, 120, 120, 255), -1)
    cv2.rectangle(icon, (11, 4), (36, 43), (248, 248, 248, 255), -1)
    for row in range(12, 38, 5):
        cv2.line(icon, (15, row), (15 + row % 17 + 4, row), (170, 90, 30, 255), 1)
    return icon


def symbol(color: int) -> np.ndarray:
    """A gear-like symbol in one gray, as in toolbars; the theme decides about the gray."""
    icon = _canvas((color, color, color))
    alpha = np.zeros((SIDE, SIDE), np.uint8)
    cv2.circle(alpha, (24, 24), 14, 255, 5)
    for angle in range(0, 360, 60):
        x, y = np.cos(np.radians(angle)), np.sin(np.radians(angle))
        cv2.line(alpha, (int(24 + 15 * x), int(24 + 15 * y)), (int(24 + 21 * x), int(24 + 21 * y)), 255, 5)
    icon[:, :, 3] = alpha
    return icon


TRANSPARENT = {'folder': folder(), 'badge': folder('plus'), 'disc': disc(), 'document': document()}


def desktop(seed: int = 3) -> np.ndarray:
    """A 960x540 screen: a wallpaper with shapes, a dark panel, a light window with text and buttons."""
    rng = np.random.default_rng(seed)
    x, y = np.meshgrid(np.linspace(0, 1, 960), np.linspace(0, 1, 540))
    screen = np.dstack([90 + 60 * x, 60 + 50 * y, 110 + 50 * x * y]).astype(np.uint8)
    for _ in range(25):
        center = int(rng.integers(0, 960)), int(rng.integers(60, 540))
        cv2.circle(screen, center, int(rng.integers(5, 45)), [int(c) for c in rng.integers(40, 180, 3)], -1)
    cv2.rectangle(screen, (0, 0), (959, 60), (45, 40, 40), -1)
    cv2.rectangle(screen, (430, 90), (940, 520), (245, 245, 245), -1)
    for row in range(9):
        cv2.putText(screen, f'Report {row * 37} file.txt', (600, 125 + row * 45), 0, 0.5, (40, 40, 40), 1)
        cv2.rectangle(screen, (850, 110 + row * 45), (920, 132 + row * 45), (180, 120 + row * 10, 60), 1 + row % 2)
    return screen


PLACES = {'panel': (200, 6), 'wallpaper': (120, 300), 'window': (470, 250)}


def show(screen: np.ndarray, icon: np.ndarray, place: tuple[int, int], scale: float = 1.0) -> tuple[int, int]:
    """Draw *icon* on *screen* like a desktop does, and return its center."""
    size = round(icon.shape[1] * scale), round(icon.shape[0] * scale)
    interpolation = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    alpha = icon[:, :, 3:].astype(np.float32) / 255
    colors = cv2.resize(icon[:, :, :3] * alpha, size, interpolation=interpolation)
    alpha = cv2.resize(alpha, size, interpolation=interpolation)[:, :, None].clip(0, 1)
    x, y = place
    part = screen[y : y + size[1], x : x + size[0]]
    part[:] = np.rint(colors + part * (1 - alpha)).clip(0, 255)
    return x + size[0] // 2, y + size[1] // 2


def png(image: np.ndarray) -> bytes:
    return cv2.imencode('.png', image)[1].tobytes()
