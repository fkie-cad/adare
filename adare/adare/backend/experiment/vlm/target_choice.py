"""Prove the picture of a recorded click: the search of a replay has to end where the click was.

A picture is compared pixel by pixel when it is cut out, but a replay searches it in many sizes. A picture with a hard
edge in it, shrunk to a few pixels, is then found along every window border, and the place itself may not even be
among the matches. So each picture is searched on the screen it was cut from, and exchanged if that fails.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from itertools import islice

from .crop_check import ClickCrop, is_same_place, other_crops
from .effect_choice import PlaceFinder

log = logging.getLogger(__name__)

_MAX_OTHERS = 10


async def prove_picture(
    screen: bytes, point: tuple[int, int], crop: ClickCrop, by_position: bool, places: PlaceFinder
) -> tuple[ClickCrop, bool] | None:
    """A crop for the click that a search finds at its place, and whether it needs the position for that.

    ``None``: neither *crop* nor another one is found there.
    """

    def candidates() -> Iterator[tuple[ClickCrop, bool]]:
        yield crop, by_position
        for other in islice(other_crops(screen, point, crop), _MAX_OTHERS):
            yield other, by_position or not other.unique

    for candidate, positioned in candidates():
        found = await places(screen, candidate.png)
        if found is None:
            return crop, by_position  # nothing to prove it with
        if _leads_there(found, candidate, positioned):
            return candidate, positioned
        log.debug('The picture %s is found elsewhere on its own screen', candidate.box)
    return None


def _leads_there(found: list[tuple[int, int, float]], crop: ClickCrop, by_position: bool) -> bool:
    here = [similarity for x, y, similarity in found if is_same_place(crop, (x, y))]
    if by_position or not here:
        return bool(here)
    return all(similarity < max(here) or is_same_place(crop, (x, y)) for x, y, similarity in found)
