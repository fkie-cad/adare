"""Choose the crop of a recorded click so that a replay clicks the same point.

A replay finds the crop on the screen and clicks its center plus the target's offset. That repeats
the recorded click only if the crop shows one place of the screen and the offset leads from its
center to the clicked point (at a screen edge the crop cannot be centered on the click).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass

log = logging.getLogger(__name__)

#: A second place this similar (0-1) may win a replay as soon as the screen changes a little
LOOKALIKE = 0.9
#: The search accepts matches from here on: with a highlight on the place itself, the other place may win
SIMILAR = 0.7
#: ... unless a detail of 5x5 pixels differs by this many brightness levels, like the number in a file name
_DETAIL = 40
_MAX_COMPARED = 200
#: Below this deviation of its pixels a crop shows nothing
_MIN_CONTRAST = 2.0
#: Shifts of the crop by up to this many pixels are the same place
_SAME_PLACE = 12
#: How far from the recorded place (pixels) a replay takes a look-alike: what `is_same_place` allows, less than a row
NEARBY = 18
#: (width, height) of the crops to try. Small ones first: they hold less that changes, like a clock next
#: to a tray icon. Wider before higher: what tells rows of a list apart is beside the click.
_SIZES = ((64, 64), (128, 64), (220, 64), (330, 64), (220, 128), (330, 200), (480, 320))
#: Moves of the smallest crop (pixels), to leave out what is beside the place, like the edge of a message
_SHIFTS = ((0, -10), (0, 10), (-10, 0), (10, 0), (0, -22), (0, 22), (-22, 0), (22, 0))
#: What an empty place is found from: a crop of this size, with this many pixels on edges, on a grid of this width
_ANCHOR, _ANCHOR_DETAIL, _ANCHOR_GRID, _MAX_ANCHORS = (128, 64), 200, 16, 40


@dataclass
class ClickCrop:
    """The crop to search in a replay, and where to click from its center."""

    png: bytes
    box: list[int]  # [left, top, right, bottom] in screen pixels
    offset: tuple[int, int]
    lookalike: float  # similarity of the most similar other place on the recorded screen
    copies: bool  # a lookalike differs in no detail either
    apart: bool  # no lookalike overlaps the crop so much that a search takes both for one place
    #: The place itself has a copy; if the crop is unique, then only by what is around the place
    repeats: bool = False
    empty: bool = False  # it shows nothing, no search finds it
    #: If only a detail sets this crop apart: a smaller one without it, to be told from the others by its position
    by_position: ClickCrop | None = None

    @property
    def unclear(self) -> bool:
        """Whether a text on the place identifies it better than this picture."""
        return self.ambiguous or self.lookalike >= SIMILAR

    @property
    def ambiguous(self) -> bool:
        """Whether even a text beside the place identifies it better than this picture."""
        return self.repeats or self.lookalike >= LOOKALIKE

    @property
    def unique(self) -> bool:
        """Whether a search can tell the place from all others."""
        return self.lookalike < LOOKALIKE or not self.copies

    @property
    def center(self) -> tuple[int, int]:
        return _center(self.box)


def choose_crop(screenshot_png: bytes, point: tuple[int, int], element: list[int] | None = None) -> ClickCrop:
    """The smallest crop around *point* (or around the box *element*) that shows only one place of the screen.

    A crop without lookalikes is better than one that differs from them in a detail. If there is neither
    (say, an empty cell of a table), ``unique`` is false and the crop is the smallest one whose
    lookalikes are at least apart, so that a search reports each of them.
    """
    import cv2
    import numpy as np

    screen = cv2.imdecode(np.frombuffer(screenshot_png, np.uint8), cv2.IMREAD_COLOR)
    if screen is None:
        raise ValueError('cannot decode screenshot')
    crops: list[ClickCrop] = []
    for box in _boxes(point, element, screen.shape[1], screen.shape[0]):
        crop = _crop(screen, point, box)
        crop.repeats = not (crops[0] if crops else crop).unique
        if crop.lookalike < LOOKALIKE:
            return crop
        crops.append(crop)
    if distinct := next((crop for crop in crops if crop.unique), None):
        shown = [crop for crop in crops if not crop.empty]
        distinct.by_position = next((crop for crop in shown if crop.apart), shown[0])
        return distinct
    if crops[-1].empty and (anchor := _nearest_anchor(screen, point)):
        return anchor
    log.warning('Click at %s: other places of the screen look like its crop', point)
    return next((crop for crop in crops if crop.apart), crops[0])


def other_crops(screenshot_png: bytes, point: tuple[int, int], crop: ClickCrop) -> Iterator[ClickCrop]:
    """More crops for a click whose *crop* a search does not find at its place, the best first.

    Around a place that repeats, a crop is unique only by what is beside it: smaller ones without that come first.
    """
    import cv2
    import numpy as np

    screen = cv2.imdecode(np.frombuffer(screenshot_png, np.uint8), cv2.IMREAD_COLOR)
    height, width = screen.shape[:2]
    w, h = _SIZES[0]
    moved = [(point[0] - w // 2 + dx, point[1] - h // 2 + dy) for dx, dy in _SHIFTS]
    small = [[x, y, x + w, y + h] for x, y in moved if 0 <= x <= width - w and 0 <= y <= height - h]
    larger = [box for box in _boxes(point, None, width, height) if box != crop.box]
    for box in small + larger if crop.repeats else larger + small:
        other = _crop(screen, point, box)
        other.repeats = crop.repeats
        if not other.empty:
            yield other


def is_same_place(crop: ClickCrop, place: tuple[int, int]) -> bool:
    """Whether a match centered at *place* is where the crop was taken."""
    return all(abs(a - b) <= _SAME_PLACE for a, b in zip(crop.center, place, strict=True))


def is_visible(screenshot_png: bytes, picture_png: bytes) -> bool:
    """Whether the screen shows the picture, apart from a highlight."""
    import cv2
    import numpy as np

    screen, picture = (
        cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR) for png in (screenshot_png, picture_png)
    )
    return bool(cv2.matchTemplate(screen, picture, cv2.TM_CCOEFF_NORMED).max() >= LOOKALIKE)


def _boxes(point: tuple[int, int], element: list[int] | None, width: int, height: int) -> list[list[int]]:
    """The boxes to try, smallest first, cut off at the screen edges."""
    boxes = [element] if element else []
    left, top, right, bottom = element or (*point, *point)
    x, y = (left + right) // 2, (top + bottom) // 2
    for w, h in _SIZES:
        w, h = max(w, right - left), max(h, bottom - top)
        box = [max(0, x - w // 2), max(0, y - h // 2), min(width, x - w // 2 + w), min(height, y - h // 2 + h)]
        if box not in boxes:
            boxes.append(box)
    return boxes


def _crop(screen, point: tuple[int, int], box: list[int]) -> ClickCrop:
    import cv2

    left, top, right, bottom = box
    picture = screen[top:bottom, left:right]
    ok, encoded = cv2.imencode('.png', picture)
    if not ok:
        raise ValueError('cannot encode crop')
    scores = cv2.matchTemplate(screen, picture, cv2.TM_CCOEFF_NORMED)
    empty = bool(picture.std(axis=(0, 1)).max() < _MIN_CONTRAST)
    if empty:
        scores[:] = 1
    _around(scores, left, top, _SAME_PLACE, _SAME_PLACE)[:] = 0
    near = _around(scores, left, top, (right - left) // 2, (bottom - top) // 2)
    x, y = _center(box)
    return ClickCrop(
        png=encoded.tobytes(),
        box=box,
        offset=(point[0] - x, point[1] - y),
        copies=_has_copy(screen, picture, scores),
        lookalike=min(max(float(scores.max()), 0.0), 1.0),
        apart=float(near.max()) < LOOKALIKE,
        empty=empty,
    )


def _nearest_anchor(screen, point: tuple[int, int]) -> ClickCrop | None:
    """The nearest crop that shows only one place of the screen, for a click into an empty text or window."""
    import cv2
    import numpy as np

    width, height = _ANCHOR
    edges = cv2.morphologyEx(screen, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)).max(axis=2) > _DETAIL
    sums = cv2.integral(edges.astype(np.uint8))
    detail = sums[height:, width:] - sums[:-height, width:] - sums[height:, :-width] + sums[:-height, :-width]
    grid = detail[::_ANCHOR_GRID, ::_ANCHOR_GRID]
    tops, lefts = (axis * _ANCHOR_GRID for axis in np.nonzero(grid >= _ANCHOR_DETAIL))
    distance = np.hypot(lefts + width // 2 - point[0], tops + height // 2 - point[1])
    for i in np.argsort(distance, kind='stable')[:_MAX_ANCHORS]:
        left, top = int(lefts[i]), int(tops[i])
        crop = _crop(screen, point, [left, top, left + width, top + height])
        if crop.lookalike < SIMILAR:
            return crop
    return None


def _has_copy(screen, picture, scores) -> bool:
    """Whether a place of *scores* from LOOKALIKE differs from *picture* in no detail."""
    import cv2
    import numpy as np

    rows, columns = np.nonzero((scores >= LOOKALIKE) & (scores == cv2.dilate(scores, np.ones((9, 9), np.uint8))))
    if len(rows) > _MAX_COMPARED:
        return True
    height, width = picture.shape[:2]
    for x, y in zip(columns, rows, strict=True):
        difference = cv2.absdiff(screen[y : y + height, x : x + width], picture).astype(np.float32)
        if cv2.blur(difference, (5, 5)).max() < _DETAIL:
            return True
    return False


def _around(scores, x: int, y: int, dx: int, dy: int):
    """The part of *scores* up to *dx*, *dy* from (x, y)."""
    return scores[max(0, y - dy) : y + dy + 1, max(0, x - dx) : x + dx + 1]


def _center(box: list[int]) -> tuple[int, int]:
    """The point a search reports for a match at *box*."""
    left, top, right, bottom = box
    return left + (right - left) // 2, top + (bottom - top) // 2
