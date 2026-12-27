"""Find a cell of a table or spreadsheet where its row and its column cross.

The texts come from the text recognition of the CV server. In a spreadsheet, the letters of the
columns and the numbers of the rows are short and often misread or missed, so each is only believed if
its neighbors go on counting, and the grid lines tell which cells there are. In any other table, the two
texts have to be on the screen once.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from adare.types.targets import Cell

if TYPE_CHECKING:
    import numpy as np

Point = tuple[int, int]
Text = dict[str, Any]

_EDGE = 8  # brightness levels between a grid line and the cells
_COVERED = 0.6  # part of a grid line that has to be visible (cells can be filled or hold long texts)
_HEADER, _SEPARATES = 6, 0.9  # pixels around the middle of a header, part of them that a line has to cross
_MIN_GAP, _MAX_GAP = 8, 600  # pixels between two grid lines
_HEADERS = 3  # so many letters or numbers in a row make a spreadsheet
_ALIGNED = 6  # pixels
_MAX_ASIDE = 250  # pixels from a cell to the middle of its header
_MIN_READ = 0.7  # confidence of a text that no neighbor confirms
#: What the text recognition may read in front of a line: tree arrows, bullets, stars (as the CV server does)
_LEADING_SIGNS = re.compile(r'^[^\w\s]{1,2}\s*')


class AmbiguousCellError(ValueError):
    """The row or the column could be several places."""


@dataclass
class FoundCell:
    center: Point
    box: tuple[int, int, int, int] | None = None  # left, top, right, bottom; None without grid lines


@dataclass
class _Span:
    """One column or row of a spreadsheet: from one grid line to the next."""

    start: int
    end: int
    number: int | None = None  # A = 1


@dataclass
class Sheet:
    """The visible cells of a spreadsheet."""

    columns: list[_Span]
    rows: list[_Span]

    def find(self, cell: Cell) -> FoundCell | None:
        column = next((span for span in self.columns if span.number == _column_number(cell.column)), None)
        row = next((span for span in self.rows if str(span.number) == cell.row), None)
        if column is None or row is None:
            return None
        center = (column.start + column.end) // 2, (row.start + row.end) // 2
        return FoundCell(center, (column.start, row.start, column.end, row.end))

    def cell_at(self, point: Point) -> Cell | None:
        column, row = (
            next((span.number for span in spans if span.start < place < span.end), None)
            for spans, place in ((self.columns, point[0]), (self.rows, point[1]))
        )
        return Cell(row=str(row), column=_column_name(column)) if row and column else None


def is_line(text: str, wanted: str) -> bool:
    """Whether a recognized line is *wanted* and nothing more."""
    line, wanted = text.strip().casefold(), wanted.strip().casefold()
    return wanted in (line, _LEADING_SIGNS.sub('', line))


def is_sheet_address(cell: Cell) -> bool:
    return _column_number(cell.column) is not None and cell.row.isdecimal()


def find_cell(png: bytes, texts: list[Text], cell: Cell) -> FoundCell | None:
    """Where *cell* is on the screen, or None if it is not there.

    Raises:
        AmbiguousCellError: If a text that names it is on the screen several times
    """
    if is_sheet_address(cell):
        sheet = read_sheet(png, texts)
        return sheet.find(cell) if sheet else None
    texts = [text for text in texts if text.get('confidence', 0) >= _MIN_READ]
    rows = [text for text in texts if is_line(text['text'], cell.row)]
    columns = [text for text in texts if is_line(text['text'], cell.column)]
    if rows:  # what is below the row is no header of its column
        columns = [text for text in columns if text['y'] < max(row['y'] for row in rows) - _ALIGNED]
    if columns:
        rows = [text for text in rows if text['y'] > min(column['y'] for column in columns) + _ALIGNED]
    for name, found in ((cell.row, rows), (cell.column, columns)):
        if len(found) > 1:
            raise AmbiguousCellError(f"'{name}' is on the screen {len(found)} times")
    return FoundCell((round(columns[0]['x']), round(rows[0]['y']))) if rows and columns else None


def read_sheet(png: bytes, texts: list[Text]) -> Sheet | None:
    """The spreadsheet on the screen, if there is one."""
    import cv2
    import numpy as np

    letters = _groups([(text, number) for text in texts if (number := _column_number(text['text']))], 'y')
    if not letters:
        return None
    screen = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_GRAYSCALE)
    if screen is None:
        raise ValueError('cannot decode screenshot')
    numbers = _groups(
        [(text, int(text['text'])) for text in texts if re.fullmatch(r'[1-9]\d{0,6}', text['text'].strip())], 'x'
    )
    for header in letters:
        for side in numbers:
            if sheet := _sheet(screen, header, side):
                return sheet
    return None


def _sheet(screen: np.ndarray, header: list[tuple[Text, int]], side: list[tuple[Text, int]]) -> Sheet | None:
    top, left = round(header[0][0]['y']), round(side[0][0]['x'])
    below = [(text, number) for text, number in side if text['y'] > top]
    beside = [(text, number) for text, number in header if text['x'] > left]
    if len(below) < _HEADERS or len(beside) < _HEADERS:
        return None
    bottom, right = round(max(text['y'] for text, _ in below)), round(max(text['x'] for text, _ in beside))
    names, counts = screen[max(0, top - _HEADER) : top + _HEADER], screen[:, max(0, left - _HEADER) : left + _HEADER]
    columns = _spans(_lines(screen[top:bottom, :].T, names.T), [(text['x'], number) for text, number in beside])
    rows = _spans(_lines(screen[:, left:right], counts), [(text['y'], number) for text, number in below])
    if not columns or not rows:
        return None
    # The numbers are directly beside the first column; numbers further away are contents of cells
    first = columns[0].start
    return Sheet(columns, rows) if first - _MAX_GAP / 4 < left < first and top < rows[0].start else None


def _lines(across: np.ndarray, header: np.ndarray | None = None) -> list[int]:
    """The rows of the picture that hold a line from one side to the other.

    Texts below each other can look like one. A real one also separates the *header*.
    """
    import cv2
    import numpy as np

    def changes(picture: np.ndarray) -> np.ndarray:
        return (np.abs(np.diff(picture.astype(np.int16), axis=0)) > _EDGE).astype(np.uint8)

    edges = changes(across)
    # A line that crosses hides a few pixels
    covered = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((1, 7), np.uint8)).mean(axis=1) >= _COVERED
    if header is not None:
        separates = (changes(header).mean(axis=1) >= _SEPARATES).astype(np.uint8)
        covered &= cv2.dilate(separates, np.ones((3, 1), np.uint8))[:, 0] > 0
    lines: list[int] = []
    for place in np.nonzero(covered)[0]:
        if not lines or place - lines[-1] >= _MIN_GAP:
            lines.append(int(place) + 1)
    return lines


def _spans(lines: list[int], read: list[tuple[float, int]]) -> list[_Span]:
    """The spans between the *lines* with their numbers, as far as those are certain."""
    spans = [_Span(start, end) for start, end in pairwise(lines) if end - start <= _MAX_GAP]
    found = []
    for index, span in enumerate(spans):
        inside = [number for place, number in read if span.start < place < span.end]
        if len(inside) == 1:
            found.append((index, inside[0]))
    # Right is what goes on counting from one of its neighbors: a misread one does not, a hidden column does
    steps = [number - index for index, number in found]
    sure = [reading for at, reading in enumerate(found) if steps[at] in (steps[at - 1 : at] + steps[at + 1 : at + 2])]
    if len(sure) < _HEADERS or any(later[1] <= earlier[1] for earlier, later in pairwise(sure)):
        return []
    for index, number in sure:
        spans[index].number = number
    for (index, number), (later_index, later_number) in pairwise(sure):
        if later_number - number == later_index - index:
            for between in range(index + 1, later_index):
                spans[between].number = number + between - index
    return spans[sure[0][0] : sure[-1][0] + 1]


def _groups(read: list[tuple[Text, int]], axis: str) -> list[list[tuple[Text, int]]]:
    """Those in one line along the other axis, the largest groups first."""
    groups: list[list[tuple[Text, int]]] = []
    for text, number in sorted(read, key=lambda one: one[0][axis]):
        if groups and text[axis] - groups[-1][-1][0][axis] <= 2 and text[axis] - groups[-1][0][0][axis] <= _ALIGNED:
            groups[-1].append((text, number))
        else:
            groups.append([(text, number)])
    return sorted((group for group in groups if len(group) >= _HEADERS), key=len, reverse=True)[:6]


def _column_number(name: str) -> int | None:
    name = name.strip()
    if not re.fullmatch('[A-Z]{1,3}', name):
        return None
    number = 0
    for letter in name:
        number = number * 26 + ord(letter) - ord('A') + 1
    return number


def _column_name(number: int) -> str:
    name = ''
    while number:
        number, letter = divmod(number - 1, 26)
        name = chr(ord('A') + letter) + name
    return name


def header_above(png: bytes, texts: list[Text], row: Text, point: Point) -> Text | None:
    """The header of the column at *point*, in a table with the text *row* in the clicked line.

    From the row up, each line that is aligned with it is a row too. The topmost one is the header if a
    line or another background sets it off from the rows; without that sign there is none.
    """
    import cv2
    import numpy as np

    def aligned(one: Text, other: Text) -> bool:
        return any(abs(a - b) <= _ALIGNED for a, b in zip(_sides(one), _sides(other), strict=True))

    lines: list[list[Text]] = []
    for text in sorted(texts, key=lambda text: -text['y']):
        if text['y'] > row['y'] + _ALIGNED:
            continue
        if lines and lines[-1][0]['y'] - text['y'] <= _ALIGNED:
            lines[-1].append(text)
        else:
            lines.append([text])
    if len(lines) < 2:
        return None
    column = [lines[0]]
    gaps: list[float] = []
    for line in lines[1:]:
        gap = column[-1][0]['y'] - line[0]['y']
        if gap > (2 * max(gaps) if gaps else 80) or not any(aligned(text, row) for text in line):
            break
        gaps.append(gap)
        column.append(line)
    header = column[-1]
    rows = gaps[:-1]  # the last one is between the first row and the header
    if len(rows) < _HEADERS - 1 or max(rows) - min(rows) > _ALIGNED or len(header) < 2:
        return None
    screen = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_GRAYSCALE)
    left, right = (round(place) for place in (min(t['x'] for t in header), max(t['x'] for t in header)))
    bottom = round(max(text['y'] + text.get('height', 18) / 2 for text in header)) - 3
    if screen is None or not _lines(screen[bottom : round(column[-2][0]['y']), left:right]):
        return None
    nearest = min(header, key=lambda text: abs(text['x'] - point[0]))
    return nearest if abs(nearest['x'] - point[0]) <= _MAX_ASIDE else None


def _sides(text: Text) -> tuple[float, float, float]:
    half = (text.get('width') or 7 * len(text['text'])) / 2
    return text['x'] - half, text['x'], text['x'] + half
