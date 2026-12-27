"""Choose the generated check of a recorded step: one that fails if the step did nothing.

A picture of what changed is only a check if the search does not find it on the screen before the step.
A selected row looks like the row next to it, and a small picture is soon found somewhere. So each picture is
searched on the screen before, the way a replay searches. If none passes, a new text is taken, such as
``"a.txt" selected``: reading a whole screen takes seconds, so pictures come first.

Nothing that changes by itself belongs into a check: a row that says "Today, 19:08" says something else tomorrow.
"""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .effect_verify import Effect, EffectCrop, effect_crops
from .text_target import CHANGES, TextReader, escaped, read_reliably, text_reader

log = logging.getLogger(__name__)

#: Whether a search finds the picture (second) on the screen (first), both PNG. ``None``: it could not search
ImageFinder = Callable[[bytes, bytes], Awaitable[bool | None]]
#: Where a search finds the picture (second) on the screen (first): (x, y, similarity). ``None``: it could not search
PlaceFinder = Callable[[bytes, bytes], Awaitable[list[tuple[int, int, float]] | None]]

#: As sure as a replay has to be (``MCPTargetResolver.confidence_floor``)
_FOUND = 0.7
_MAX_SEARCHED = 5  # pictures
_MIN_READ = 0.8  # confidence of the text recognition, which read the text twice
_MIN_LETTERS = 4
#: Changed pixels in a new text: two other digits are enough, but a text that was only read differently has none
_MIN_NEW = 20
#: A text this close to where the pointer has gone (pixels) may be a tooltip
_HOVER_X, _HOVER_Y = 200, 60
_VOLATILE = re.compile(rf'{CHANGES.pattern}|\b(today|yesterday|just now|heute|gestern)\b', re.IGNORECASE)
_QUOTES = re.compile('["\'\u2018-\u201f\u00ab\u00bb]+')


@dataclass
class ScreenSearch:
    """How a replay reads and searches a screen, as far as it is available while recording."""

    read_texts: TextReader | None = None
    shows: ImageFinder | None = None
    places: PlaceFinder | None = None


@dataclass
class Check:
    """The target of a check: a picture, or the pattern of a text."""

    crop: EffectCrop | None = None
    pattern: str | None = None
    reason: str | None = None  # why there is none
    rejected: list[str] = field(default_factory=list)


def place_finder(url: str) -> PlaceFinder:
    """Searches with the CV server at *url*."""
    from adare.backend.experiment.target_resolver import CVServerClient, TargetResolutionError

    client = CVServerClient(url, timeout=30.0)

    async def places(screen: bytes, picture: bytes) -> list[tuple[int, int, float]] | None:
        try:
            data = await client.call_tool(
                'find_icon',
                {
                    'icon_base64': base64.b64encode(picture).decode(),
                    'screenshot_base64': base64.b64encode(screen).decode(),
                    'threshold': _FOUND,
                },
            )
        except TargetResolutionError as exc:
            log.warning('A recorded picture could not be tried: %s', exc)
            return None
        found = zip(data.get('locations', []), data.get('similarities', []), strict=True)
        return [(place[0], place[1], similarity) for place, similarity in found if similarity >= _FOUND]

    return places


def image_finder(url: str) -> ImageFinder:
    """Searches with the CV server at *url*."""
    find = place_finder(url)

    async def shows(screen: bytes, picture: bytes) -> bool | None:
        places = await find(screen, picture)
        return None if places is None else bool(places)

    return shows


def screen_search(url: str) -> ScreenSearch:
    """Reads and searches with the CV server at *url*, as a replay does."""
    return ScreenSearch(text_reader(url), image_finder(url), place_finder(url))


async def choose_check(
    before: bytes,
    after: bytes,
    confirm: bytes | None = None,
    *,
    hovered: tuple[int, int] | None = None,
    about: list[str] | None = None,
    search: ScreenSearch | None = None,
) -> Check:
    """The check for a step between the screens *before* and *after*. *about*: the names and texts of the step."""
    effect = effect_crops(before, after, confirm, hovered)
    search = search or ScreenSearch()
    check = Check(reason=effect.reason)
    for crop in effect.crops[:_MAX_SEARCHED]:
        problem = await _problem(crop, before, effect.settled, search)
        if problem is None:
            check.crop, check.reason = crop, None
            return check
        check.rejected.append(problem)
        check.reason = problem
    if effect.changed is not None and search.read_texts:
        old = await search.read_texts(before)
        new = await read_reliably(search.read_texts, effect.settled)
        check.pattern = new_text(old, new, effect, about or [], hovered)
        if check.pattern:
            check.reason = None
    return check


async def _problem(crop: EffectCrop, before: bytes, after: bytes, search: ScreenSearch) -> str | None:
    """Why the picture is no check, if so."""
    if search.shows and await search.shows(before, crop.png):
        return 'it is found on the screen before the step too'
    if search.read_texts and any(_VOLATILE.search(text['text']) for text in await search.read_texts(crop.png)):
        return 'it shows a time or a size'
    if search.shows and await search.shows(after, crop.png) is False:
        return 'it is not found where it was taken'
    return None


def new_text(
    old: list[dict[str, Any]],
    new: list[dict[str, Any]],
    effect: Effect,
    about: list[str],
    hovered: tuple[int, int] | None = None,
) -> str | None:
    """A pattern for a text that the step brought: best with what the step is *about* in it, then the largest."""
    found = []
    for text in new:
        x, y = text['x'], text['y']
        width, height = text.get('width') or 7 * len(text['text']), text.get('height') or 18
        if text.get('confidence', 0) < _MIN_READ or not _is_new_there(effect, (x, y), (width, height)):
            continue
        if hovered and abs(x - hovered[0]) <= _HOVER_X and abs(y - hovered[1]) <= _HOVER_Y:
            continue
        line = str(text['text']).strip()
        pattern = _pattern(line, about)
        if pattern and not any(re.search(pattern, str(other['text']), re.IGNORECASE) for other in old):
            named = any(word.casefold() in line.casefold() for word in about if len(word) >= _MIN_LETTERS)
            found.append(((named, height, -y), pattern))
    return max(found)[1] if found else None


def _is_new_there(effect: Effect, center: tuple[float, float], size: tuple[float, float]) -> bool:
    x, y, half_w, half_h = *center, size[0] / 2, size[1] / 2
    around = effect.changed[
        max(0, int(y - half_h)) : int(y + half_h) + 1, max(0, int(x - half_w)) : int(x + half_w) + 1
    ]
    return int(around.sum()) >= _MIN_NEW


def _pattern(line: str, about: list[str]) -> str | None:
    """Matches the line up to what changes by itself, however its spaces and quotes are read."""
    changing = _VOLATILE.search(line)
    if changing:
        line = line[: changing.start()].rstrip(' ([{<,;:-–—|·')
    for typed in about:  # behind a typed text there may be a cursor
        if len(typed) >= _MIN_LETTERS and line.casefold().startswith(typed.casefold()):
            line = line[: len(typed)]
    if sum(char.isalpha() for char in line) < _MIN_LETTERS:
        return None
    return r'\s*'.join('.?'.join(escaped(part) for part in _QUOTES.split(word)) for word in line.split())
