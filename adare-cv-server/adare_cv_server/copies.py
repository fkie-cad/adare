"""Which places show the same picture as the best match.

Scores cannot tell: those of equal copies differ by rounding, or by the weights of the methods that
found them, and two different icons can have the same score. So the places themselves are compared.
"""

from typing import Any

import cv2
import numpy as np

from .constants import CopyConstants as Settings


def add_equal_copies(result: dict[str, Any], screenshot: np.ndarray, mask: np.ndarray | None) -> dict[str, Any]:
    """*result* of an icon search with ``equal_to_best``: the indices of the best match and of its copies.

    *screenshot* is BGR. *mask* is 0 where the icon is transparent: what is behind it does not count.
    """
    if not result.get('locations'):
        return result
    places = list(zip(result['locations'], result['sizes'], strict=True))
    best = int(np.argmax(result['similarities']))
    center, size = places[best]
    weights = _inside(mask, size)
    picture = _cut(screenshot, center, size)
    equal = [best]
    if picture is not None:
        equal += [
            i
            for i, (other, other_size) in enumerate(places)
            if i != best
            and np.abs(np.subtract(size, other_size)).max() <= Settings.SHIFT
            and _is_copy(screenshot, picture, weights, other, size)
        ]
    return {**result, 'equal_to_best': sorted(equal)}


def _inside(mask: np.ndarray | None, size: list[int]) -> np.ndarray:
    """1 where the icon is, without its border: a match may be a pixel off."""
    width, height = size
    whole = np.ones((height, width), np.uint8)
    if mask is not None:
        whole = (cv2.resize(mask, (width, height), interpolation=cv2.INTER_AREA) == 255).astype(np.uint8)
    border = np.ones((2 * Settings.SHIFT + 1,) * 2, np.uint8)
    inside = cv2.erode(whole, border, borderType=cv2.BORDER_CONSTANT, borderValue=0)
    return inside if inside.sum() >= Settings.MIN_PIXELS else whole


def _cut(screenshot: np.ndarray, center: tuple[int, int], size: list[int]) -> np.ndarray | None:
    """The picture of *size* around *center*, None if it is not all on the screen."""
    left, top = int(center[0]) - size[0] // 2, int(center[1]) - size[1] // 2
    if left < 0 or top < 0 or left + size[0] > screenshot.shape[1] or top + size[1] > screenshot.shape[0]:
        return None
    return screenshot[top : top + size[1], left : left + size[0]]


def _is_copy(
    screenshot: np.ndarray, picture: np.ndarray, weights: np.ndarray, center: tuple[int, int], size: list[int]
) -> bool:
    shifts = range(-Settings.SHIFT, Settings.SHIFT + 1)
    for x, y in sorted(((x, y) for x in shifts for y in shifts), key=lambda shift: abs(shift[0]) + abs(shift[1])):
        other = _cut(screenshot, (center[0] + x, center[1] + y), size)
        if other is None:
            continue
        difference = cv2.absdiff(picture, other).max(axis=2).astype(np.float32) * weights
        if cv2.blur(difference, (3, 3)).max() <= Settings.DIFFERENCE:
            return True
    return False
