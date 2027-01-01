"""Small pictures of where a GUI step did its input, before and after it.

They answer "was the right place clicked, and what happened there?" without full screenshots: a picture is a
cutout of the frames that the effect check has in memory anyway, costs no screenshot and takes about 8 KB.
:data:`MAX_BYTES` limits all pictures of a run, equal ones are stored once. What is on the picture stays as it
was on the screen: where the click went is in the event data, and the report draws it on top.
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Any

from adare.helperfunctions.image import changed_box, encode_webp, shrink

log = logging.getLogger(__name__)

ENV_VAR = 'ADARE_STEP_PICTURES'
#: Size of one view in pixels; a larger area (a drag, a whole window) is scaled down to it
VIEW = (480, 300)
MARGIN = 40
QUALITY = 70
#: All pictures of a run together. A long loop stops adding pictures, its events go on.
MAX_BYTES = 3_000_000
FOLDER = 'steps'

Point = tuple[int, int]


def pictures_wanted(settings) -> bool:
    """On by default; off with ``forensic_logging: false`` or ``ADARE_STEP_PICTURES=off``."""
    if os.environ.get(ENV_VAR, '').strip().lower() in ('0', 'off', 'no', 'false'):
        return False
    return getattr(settings, 'forensic_logging', True) is not False


class StepPictures:
    """Stores the pictures of one run in ``<reporting folder>/steps``."""

    def __init__(self, reporting_dir: Path | None, max_bytes: int = MAX_BYTES):
        self.folder = reporting_dir / FOLDER if reporting_dir else None
        self.max_bytes = max_bytes
        self._used: int | None = None

    def add(self, before, after, points: list[Point]) -> dict[str, Any] | None:
        """Store the cutout of both frames around *points*, or around what changed if there are none.

        Returns what the event needs to show it: the ``path`` in the run folder, the ``view`` size of one frame
        (*before* is on the left, *after* on the right), and the ``points`` inside a view.
        """
        import numpy as np

        if self.folder is None or before is None or (self._used or 0) >= self.max_bytes:
            return None
        if after is not None and after.shape != before.shape:  # the resolution changed: not comparable
            after = None
        area = _area(before, after, points)
        if area is None:
            return None
        x, y, width, height = area
        views = [shrink(frame[y : y + height, x : x + width], *VIEW) for frame in (before, after) if frame is not None]
        scale = views[0].shape[1] / width
        path = self._store(self.folder, np.hstack(views))
        if path is None:
            return None
        return {
            'path': path,
            'view': [views[0].shape[1], views[0].shape[0]],
            'points': [[round((px - x) * scale), round((py - y) * scale)] for px, py in points],
            'after': after is not None,
        }

    def _store(self, folder: Path, image) -> str | None:
        try:
            data = encode_webp(image, QUALITY)
            folder.mkdir(parents=True, exist_ok=True)
            if self._used is None:  # a dev session continues in the folder it has
                self._used = sum(old.stat().st_size for old in folder.glob('*.webp'))
            file = folder / f'{hashlib.sha256(data).hexdigest()[:16]}.webp'
            if not file.exists():
                if self._used + len(data) > self.max_bytes:
                    log.info('Step pictures: the limit of this run is reached, no more are stored')
                    self._used = self.max_bytes
                    return None
                file.write_bytes(data)
                self._used += len(data)
        except (OSError, ValueError) as e:
            log.warning(f'Step pictures: could not store a picture: {e}')
            return None
        return f'reporting/{FOLDER}/{file.name}'


def _area(before, after, points: list[Point]) -> tuple[int, int, int, int] | None:
    """(x, y, width, height) of the screen that the picture shows."""
    screen_h, screen_w = before.shape[:2]
    if points:
        left, top = (min(point[axis] for point in points) for axis in (0, 1))
        right, bottom = (max(point[axis] for point in points) for axis in (0, 1))
    else:
        box = changed_box(before, after) if after is not None else None
        if box is None:
            return None
        left, top, right, bottom = box[0], box[1], box[0] + box[2], box[1] + box[3]
    width = min(screen_w, max(VIEW[0], right - left + 2 * MARGIN))
    height = min(screen_h, max(VIEW[1], bottom - top + 2 * MARGIN))
    x = min(max(0, (left + right - width) // 2), screen_w - width)
    y = min(max(0, (top + bottom - height) // 2), screen_h - height)
    return int(x), int(y), int(width), int(height)
