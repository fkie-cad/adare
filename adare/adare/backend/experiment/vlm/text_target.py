"""Use the text on the screen for a recorded target that its image does not identify.

An image is the better target as long as only one place looks like it. Rows of a list, equal
checkboxes and empty places are told apart by what is written on them, below them (icons), or beside them
in the same line.
A cell is named by its row and its column if the headers of the table can be told from its contents.

A text is only used if it is on the screen once, reads the same on a shifted screen, is not cut out of a
longer line, and holds nothing that changes by itself, such as a time. Otherwise the target stays what
it was: a text that a replay reads differently is worse than none.
"""

from __future__ import annotations

import base64
import io
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from PIL import Image

from ..cell_target import header_above, read_sheet

log = logging.getLogger(__name__)

#: Reads all text of a PNG: dicts with ``text``, ``confidence`` and the center ``x``, ``y`` (and ``width``, ``height``)
TextReader = Callable[[bytes], Awaitable[list[dict[str, Any]]]]
Point = tuple[int, int]
Text = dict[str, Any]

_MIN_READ = 0.9  # confidence of the text recognition
_MIN_LENGTH = 3
_WORD_GAP = 0.7  # of the height of a line; names of icons in a grid are further apart
_DRAWN = 30  # brightness levels between the parts of an icon; an empty place has less
_SHIFT = 37, 23  # pixels, to read a screen a second time
#: What changes by itself
CHANGES = re.compile(
    r'\d{1,2}[:.]\d{2}(?!\w)'  # time, also part of a date
    r'|\d{4}-\d\d|\d\d?/\d\d?/\d{2,4}'
    r'|\d\s*(%|[kmgt]i?b\b|bytes|items?\b|seconds?|minutes?)',
    re.IGNORECASE,
)
_ONLY_NUMBERS = re.compile(r'[\W\d]+')
_MAX_BELOW, _CENTERED = 70, 12  # pixels from an icon down to its name, and to the side
_MAX_BESIDE, _SAME_LINE = 900, 10  # pixels from a place to the text beside it: along the line, across


def text_reader(url: str) -> TextReader:
    """Reads with the CV server at *url*. After a failure it reads nothing more, and recording goes on."""
    from adare.backend.experiment.target_resolver import CVServerClient, TargetResolutionError

    client = CVServerClient(url, timeout=30.0)
    failed = False

    async def read(png: bytes) -> list[dict[str, Any]]:
        nonlocal failed
        if failed:
            return []
        try:
            data = await client.call_tool('get_all_text', {'screenshot_base64': base64.b64encode(png).decode()})
        except TargetResolutionError as exc:
            log.warning('Recording without reading text: %s', exc)
            failed = True
            return []
        texts: list[dict[str, Any]] = data.get('all_text', [])
        return texts

    return read


async def read_reliably(read: TextReader, png: bytes) -> list[dict[str, Any]]:
    """The texts that are read the same if the screen is shifted a little.

    The recognition splits a line or reads a letter differently from one screen to the next. All texts are
    returned, those that failed the test with confidence 0: they still count as being there twice.
    """
    texts = await read(png)
    with Image.open(io.BytesIO(png)) as screen:
        shifted = io.BytesIO()
        screen.crop((*_SHIFT, *screen.size)).save(shifted, 'PNG', compress_level=1)
    again: dict[str, list[tuple[int, int]]] = {}
    for text in await read(shifted.getvalue()) if texts else []:
        again.setdefault(text['text'].strip(), []).append((text['x'] + _SHIFT[0], text['y'] + _SHIFT[1]))
    return [
        text
        if any(max(abs(x - text['x']), abs(y - text['y'])) <= 5 for x, y in again.get(text['text'].strip(), []))
        else {**text, 'confidence': 0.0}
        for text in texts
    ]


def usable_texts(texts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The texts that identify one place, now and in a replay."""
    lines = [str(text['text']).strip().casefold() for text in texts]
    return [
        text
        for text, line in zip(texts, lines, strict=True)
        if lines.count(line) == 1
        and text.get('confidence', 0) >= _MIN_READ
        and len(line) >= _MIN_LENGTH
        and not CHANGES.search(line)
        and not _ONLY_NUMBERS.fullmatch(line)
        and not any(_continues(text, other) for other in texts if other is not text)
    ]


def _size(text: dict[str, Any]) -> tuple[float, float]:
    return text.get('width') or 7 * len(text['text']), text.get('height') or 18


def _continues(text: dict[str, Any], other: dict[str, Any]) -> bool:
    """Is *other* so close in the same line that both may be read as one the next time?"""
    (width, height), (other_width, _) = _size(text), _size(other)
    gap = abs(text['x'] - other['x']) - (width + other_width) / 2
    return bool(abs(text['y'] - other['y']) < height / 2 and gap < _WORD_GAP * height)


def target_by_text(png: bytes, point: Point, texts: list[Text], *, beside: bool = True) -> dict[str, Any] | None:
    """The target for a click at *point* that starts from a text on it, below it or (*beside*) in its line."""
    if (sheet := read_sheet(png, texts)) and (cell := sheet.cell_at(point)):
        return {'cell': {'row': cell.row, 'column': cell.column}}
    usable = usable_texts(texts)
    found = next((text for text in usable if _is_on(point, text)), None) or _name_below(png, point, texts, usable)
    if found is None and beside:
        line = [text for text in usable if abs(point[1] - text['y']) <= _SAME_LINE]
        found = min(line, key=lambda text: abs(point[0] - text['x']), default=None)
    if found is None or abs(point[0] - found['x']) > _MAX_BESIDE:
        return None
    if (
        abs(point[1] - found['y']) <= _SAME_LINE
        and not _is_on(point, found)
        and (header := header_above(png, texts, found, point)) in usable
    ):
        offset = {'x': point[0] - round(header['x']), 'y': point[1] - round(found['y'])}
        cell = {'row': found['text'].strip(), 'column': header['text'].strip()}
        return {'cell': cell, **({'offset': offset} if any(offset.values()) else {})}
    return {'text': _exactly(found['text']), 'text_match': {'mode': 'regex'}, **_offset(point, found)}


def _name_below(png: bytes, point: Point, texts: list[Text], usable: list[Text]) -> Text | None:
    """The name of the icon at *point*: the first text below it, if it is centered there."""
    x, y = point
    below = [text for text in texts if 0 < text['y'] - y <= _MAX_BELOW and abs(text['x'] - x) <= _size(text)[0] / 2]
    name = min(below, key=lambda text: text['y'], default=None)
    if name is None or name not in usable or abs(name['x'] - x) > _CENTERED:
        return None
    with Image.open(io.BytesIO(png)) as screen:
        levels = screen.convert('L').crop((x - 24, y - 24, x + 24, y + 24)).tobytes()
    return name if max(levels) - min(levels) >= _DRAWN else None


def _is_on(point: Point, text: dict[str, Any]) -> bool:
    width, height = _size(text)
    return bool(abs(point[0] - text['x']) <= width / 2 + 4 and abs(point[1] - text['y']) <= height / 2 + 4)


def _exactly(text: str) -> str:
    """A pattern for a line that is this text and nothing more."""
    return f'^{escaped(text.strip())}$'


def escaped(text: str) -> str:
    """*text* for a pattern; unlike ``re.escape`` it leaves spaces and dashes readable."""
    return re.sub(r'([\\.^$*+?{}\[\]|()])', r'\\\1', text)


def _offset(point: Point, text: dict[str, Any]) -> dict[str, Any]:
    x, y = point[0] - round(text['x']), point[1] - round(text['y'])
    # A few pixels are where on the word it was clicked: its center is as good
    return {'offset': {'x': x, 'y': y}} if not _is_on(point, text) else {}
