"""Derive a ``verify:`` image from the screens before and after a recorded step.

The recorder already sees the screen before each step; given the screen after it (and a
second "confirm" frame a moment later), :func:`derive_effect_crop` finds the region that
changed, checks that it has settled, and returns a crop of it. The recorder emits that
crop as ``verify: {exists: {image: ...}}`` on the step, so a replay proves the step
produced the screen state it produced while recording — with no authoring.

The crop has to show something that was not on the screen before: where a list has gone there is only an
empty place, which no search finds, and what was there before proves nothing.

Skipped (no verify) when nothing changed, the change is tiny (caret, noise), lies only at
the screen edges (panels, the taskbar clock), or is still changing (a progress bar,
a ticking counter) between the after and confirm frames.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from itertools import product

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


def derive_effect_crop(
    before_png: bytes, after_png: bytes, confirm_png: bytes | None = None, hovered: tuple[int, int] | None = None
):
    """Return ``(EffectCrop, None)`` or ``(None, reason)`` for why no verify is derived.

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
        return None, str(e)
    if before.shape != after.shape:
        return None, 'screen size changed'
    height, width = before.shape[:2]
    mask = (cv2.cvtColor(cv2.absdiff(before, after), cv2.COLOR_BGR2GRAY) > _NOISE).astype(np.uint8)
    ex, ey, ew, eh = screen_without_edges(width, height)
    inner = np.zeros_like(mask)
    inner[ey : ey + eh, ex : ex + ew] = 1
    mask &= inner
    if int(mask.sum()) < _MIN_CHANGED:
        return None, 'no screen change away from the edges'
    # Merge glyphs/neighbouring widgets into one region, then keep the biggest region
    merged = cv2.dilate(mask, np.ones((9, 9), np.uint8))
    count, _labels, stats, _centers = cv2.connectedComponentsWithStats(merged)
    regions = [i for i in range(1, count) if not _hover_only(stats[i, :4], hovered)]
    if not regions:
        return None, 'only the place under the pointer changed'
    # What is new to see: edges on the changed places
    detail = (cv2.morphologyEx(after, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)).max(axis=2) > _NOISE) & (
        merged > 0
    )
    regions.sort(key=lambda i: -int(detail[_slices(stats[i, :4])].sum()))
    reason = 'change too small to verify'
    for region, limit in product(regions[:_MAX_TRIES], _SIZES):
        box = _most_detailed(detail, stats[region, :4], *limit)
        x, y, w, h = box
        changed = int(mask[_slices(box)].sum())
        if changed < _MIN_CHANGED or w < _MIN_SIDE or h < _MIN_SIDE:
            continue
        if int(detail[_slices(box)].sum()) < _MIN_DETAIL:
            reason = 'something is gone, but nothing new is there'
        elif _was_there(before, after[_slices(box)]):
            reason = 'the changed region looks like a place of the screen before'
        else:
            break
    else:
        return None, reason
    settled = confirm if confirm is not None and confirm.shape == after.shape else after
    if confirm is not None and count_changed_pixels(after, settled, (x, y, w, h)) > _MAX_UNSETTLED * w * h:
        return None, 'changed region is still changing'
    ok, buf = cv2.imencode('.png', settled[y : y + h, x : x + w])
    if not ok:
        return None, 'cannot encode crop'
    return EffectCrop(png=buf.tobytes(), box=[x, y, x + w, y + h], changed_pixels=changed), None
