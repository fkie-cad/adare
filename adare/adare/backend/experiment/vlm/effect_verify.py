"""Pictures of what a recorded step changed, for its generated ``verify:``.

The recorder already sees the screen before each step; given the screen after it (and a
second "confirm" frame a moment later), :func:`effect_crops` finds the regions that
changed, checks that they have settled, and returns crops of them, the best first.
:mod:`.effect_choice` takes one that proves the step.

A crop has to show something that was not on the screen before: where a list has gone there is only an
empty place, which no search finds, and what was there before proves nothing. It ends between things: half
a row at its border is another row in a longer list.

Skipped (no verify) when nothing changed, the change is tiny (caret, noise), lies only at
the screen edges (panels, the taskbar clock), or is still changing (a progress bar,
a ticking counter) between the after and confirm frames.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from itertools import product
from typing import Any

log = logging.getLogger(__name__)

#: Grey-level difference that counts a pixel as changed
_NOISE = 25
#: Smallest change (pixels) and box side worth verifying
_MIN_CHANGED = 120
_MIN_SIDE = 16
#: Largest crops to try of a bigger change (pixels). Small ones first: they hold less that has nothing to do with the step
_SIZES = ((220, 64), (330, 128), (480, 320))
#: A change no bigger than this (pixels) under the pointer is a highlight or a tooltip
_HOVER_W, _HOVER_H = 400, 80
#: Fewer pixels with an edge than this show nothing to recognize
_MIN_DETAIL = 60
#: The crop is this similar (0-1) to a place of the screen before: finding it proves nothing
_WAS_THERE = 0.97
#: Regions to try, the one with the most to see first
_MAX_TRIES = 5
#: Share of the crop that may still change between after and confirm frames
_MAX_UNSETTLED = 0.01
#: What the border of a crop cuts is left out if that takes no more than this share of the crop
_MAX_TRIMMED = 0.45


@dataclass
class EffectCrop:
    png: bytes  # the crop, PNG-encoded
    box: list[int]  # [left, top, right, bottom] in screen pixels
    changed_pixels: int


def _decode(png: bytes):
    import cv2
    import numpy as np

    image = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError('cannot decode screenshot')
    return image


def _hover_only(box, pointer: tuple[int, int] | None) -> bool:
    if pointer is None:
        return False
    x, y, w, h = (int(v) for v in box)
    return w <= _HOVER_W and h <= _HOVER_H and x <= pointer[0] <= x + w and y <= pointer[1] <= y + h


def _slices(box) -> tuple[slice, slice]:
    x, y, w, h = (int(v) for v in box)
    return slice(y, y + h), slice(x, x + w)


def _most_detailed(detail, box, max_w: int, max_h: int) -> tuple[int, int, int, int]:
    """The part of a region with the most to see, if it is larger than a crop may be."""
    import cv2
    import numpy as np

    x, y, w, h = (int(v) for v in box)
    nw, nh = min(w, max_w), min(h, max_h)
    if (nw, nh) == (w, h):
        return x, y, w, h
    sums = cv2.integral(detail[y : y + h, x : x + w].astype(np.uint8))
    inside = sums[nh:, nw:] - sums[:-nh, nw:] - sums[nh:, :-nw] + sums[:-nh, :-nw]
    top, left = np.unravel_index(int(inside.argmax()), inside.shape)
    return x + int(left), y + int(top), nw, nh


def _was_there(before, crop) -> bool:
    import cv2

    return float(cv2.matchTemplate(before, crop, cv2.TM_CCOEFF_NORMED).max()) >= _WAS_THERE


def _whole(parts: tuple[Any, Any], box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """*box* without the letters and icons that its border cuts. A long line may cross the border.

    *parts* are the labels and the statistics of the connected edges of the screen.
    """
    import numpy as np

    labels, stats = parts
    left, top, right, bottom = box[0], box[1], box[0] + box[2], box[1] + box[3]
    most_x, most_y = int(box[2] * _MAX_TRIMMED), int(box[3] * _MAX_TRIMMED)

    def ends(line, axis: int) -> list[tuple[int, int]]:
        """First and last pixel along *axis* (0: x, 1: y) of the parts on a border line."""
        found = stats[[label for label in np.unique(line) if label]]
        return [(int(part[axis]), int(part[axis] + part[axis + 2])) for part in found]

    # What is cut at one side may show only after another side has moved
    for _ in range(4):
        old = left, top, right, bottom
        top = max([top, *(b for a, b in ends(labels[top, left:right], 1) if a < top and b - box[1] <= most_y)])
        cut = [a for a, b in ends(labels[bottom - 1, left:right], 1) if b > bottom and box[1] + box[3] - a <= most_y]
        bottom = min([bottom, *cut])
        left = max([left, *(b for a, b in ends(labels[top:bottom, left], 0) if a < left and b - box[0] <= most_x)])
        cut = [a for a, b in ends(labels[top:bottom, right - 1], 0) if b > right and box[0] + box[2] - a <= most_x]
        right = min([right, *cut])
        if (left, top, right, bottom) == old:
            break
    return left, top, right - left, bottom - top


@dataclass
class Effect:
    """What a step changed: pictures of it, or why there are none, and where the screen changed."""

    crops: list[EffectCrop]
    reason: str | None = None
    changed: Any = None  # mask of the changed and settled pixels
    settled: bytes = b''  # the PNG of the screen after the step


def effect_crops(
    before_png: bytes, after_png: bytes, confirm_png: bytes | None = None, hovered: tuple[int, int] | None = None
) -> Effect:
    """What the step changed.

    *hovered* is where the pointer has gone since the step: a small change there is not its effect.
    """
    import cv2
    import numpy as np

    from adare.backend.experiment.execution.effect_check import screen_without_edges
    from adare.helperfunctions.image import count_changed_pixels

    try:
        before, after = _decode(before_png), _decode(after_png)
        confirm = _decode(confirm_png) if confirm_png else None
    except ValueError as e:
        return Effect([], str(e))
    if before.shape != after.shape:
        return Effect([], 'screen size changed')
    height, width = before.shape[:2]
    mask = (cv2.cvtColor(cv2.absdiff(before, after), cv2.COLOR_BGR2GRAY) > _NOISE).astype(np.uint8)
    ex, ey, ew, eh = screen_without_edges(width, height)
    inner = np.zeros_like(mask)
    inner[ey : ey + eh, ex : ex + ew] = 1
    mask &= inner
    if int(mask.sum()) < _MIN_CHANGED:
        return Effect([], 'no screen change away from the edges')
    has_confirm = confirm is not None and confirm.shape == after.shape
    settled: Any = confirm if has_confirm else after
    calm = mask.copy()
    if has_confirm:
        calm[cv2.cvtColor(cv2.absdiff(after, settled), cv2.COLOR_BGR2GRAY) > _NOISE] = 0
    effect = Effect([], changed=calm, settled=confirm_png if has_confirm and confirm_png else after_png)
    # Merge glyphs/neighbouring widgets into one region, then keep the biggest region
    merged = cv2.dilate(mask, np.ones((9, 9), np.uint8))
    count, _labels, stats, _centers = cv2.connectedComponentsWithStats(merged)
    regions = [i for i in range(1, count) if not _hover_only(stats[i, :4], hovered)]
    if not regions:
        effect.reason = 'only the place under the pointer changed'
        return effect
    # What is new to see: edges on the changed places
    edges = cv2.morphologyEx(after, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)).max(axis=2) > _NOISE
    detail = edges & (merged > 0)
    _, labels, part_stats, _ = cv2.connectedComponentsWithStats(edges.astype(np.uint8))
    regions.sort(key=lambda i: -int(detail[_slices(stats[i, :4])].sum()))
    effect.reason = 'change too small to verify'
    boxes: list[tuple[int, int, int, int]] = []
    for limit, region in product(_SIZES, regions[:_MAX_TRIES]):
        box = _whole((labels, part_stats), _most_detailed(detail, stats[region, :4], *limit))
        x, y, w, h = box
        if box in boxes or w < _MIN_SIDE or h < _MIN_SIDE or int(mask[_slices(box)].sum()) < _MIN_CHANGED:
            continue
        boxes.append(box)
        if int(detail[_slices(box)].sum()) < _MIN_DETAIL:
            effect.reason = 'something is gone, but nothing new is there'
        elif _was_there(before, after[_slices(box)]):
            effect.reason = 'the changed region looks like a place of the screen before'
        elif has_confirm and count_changed_pixels(after, settled, box) > _MAX_UNSETTLED * w * h:
            effect.reason = 'changed region is still changing'
        else:
            png = cv2.imencode('.png', settled[_slices(box)])[1].tobytes()
            effect.crops.append(EffectCrop(png, [x, y, x + w, y + h], int(mask[_slices(box)].sum())))
    if effect.crops:
        effect.reason = None
    return effect
