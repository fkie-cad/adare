"""A cell is where a row and a column cross, and nothing is clicked if one of them is unclear."""

import base64

import cv2
import numpy as np
import pytest

from adare.backend.experiment import target_resolver as tr
from adare.backend.experiment.cell_target import AmbiguousCellError, find_cell, read_sheet
from adare.backend.experiment.execution.base import get_target_info, serialize_target
from adare.backend.experiment.variable_resolver import VariableResolver
from adare.backend.experiment.vlm.recorder import PlaybookRecorder
from adare.database.api.playbook import PlaybookApi
from adare.types.actions import converter
from adare.types.playbook import parse_playbook
from adare.types.targets import Cell, Target

pytestmark = pytest.mark.unit

LEFT, TOP, HEIGHT = 100, 200, 24
WIDTHS = (80, 140, 60, 100, 90, 120)


def _text(text, x, y, confidence=0.95):
    return {'text': text, 'x': x, 'y': y, 'width': 8 * len(text), 'height': 16, 'confidence': confidence}


def _png(screen):
    return cv2.imencode('.png', screen)[1].tobytes()


def _sheet(names='ABCDEF', first=1, move=0):
    """A spreadsheet of 20 rows: its picture, its header texts, and the edges of its columns."""
    screen = np.full((800, 900, 3), 255, np.uint8)
    edges = [LEFT + 40 + move + sum(WIDTHS[:n]) for n in range(len(WIDTHS) + 1)]
    for x in edges:
        cv2.line(screen, (x, TOP), (x, TOP + 21 * HEIGHT), (205, 205, 205))
    for row in range(22):
        cv2.line(screen, (LEFT + move, TOP + row * HEIGHT), (edges[-1], TOP + row * HEIGHT), (205, 205, 205))
    texts = [_text(name, (a + b) // 2, TOP + 12) for name, a, b in zip(names, edges, edges[1:], strict=False)]
    texts += [_text(str(first + row), LEFT + 20 + move, TOP + HEIGHT * (row + 1) + 12) for row in range(20)]
    return _png(screen), texts, edges


def _row(number):
    return TOP + HEIGHT * number + 12


def test_a_cell_of_a_spreadsheet_is_its_middle():
    png, texts, edges = _sheet()
    found = find_cell(png, texts, Cell(row=7, column='B'))
    assert abs(found.center[0] - (edges[1] + edges[2]) // 2) <= 1 and abs(found.center[1] - _row(7)) <= 1
    assert abs(found.box[0] - edges[1]) <= 1 and abs(found.box[2] - edges[2]) <= 1


def test_it_is_found_after_scrolling_and_moving():
    png, texts, edges = _sheet('KLMNOP', first=95, move=33)
    found = find_cell(png, texts, Cell(row=101, column='M'))
    assert edges[2] < found.center[0] < edges[3] and abs(found.center[1] - _row(7)) <= 1
    assert find_cell(png, texts, Cell(row=7, column='B')) is None


@pytest.mark.parametrize('read', [None, 'E', '8'])
def test_the_neighbors_correct_a_header_that_is_missed_or_misread(read):
    png, texts, edges = _sheet()
    texts[2:3] = [{**texts[2], 'text': read}] if read else []
    assert edges[2] < find_cell(png, texts, Cell(row=3, column='C')).center[0] < edges[3]
    assert edges[4] < find_cell(png, texts, Cell(row=3, column='E')).center[0] < edges[5]


def test_a_hidden_column_does_not_shift_the_others():
    png, texts, edges = _sheet('ABDEFG')
    assert find_cell(png, texts, Cell(row=3, column='C')) is None
    assert edges[2] < find_cell(png, texts, Cell(row=3, column='D')).center[0] < edges[3]


def test_what_nothing_confirms_is_not_clicked():
    png, texts, _ = _sheet()
    texts[5]['text'] = 'K'
    assert find_cell(png, texts, Cell(row=3, column='K')) is None
    assert find_cell(png, texts, Cell(row=3, column='F')) is None
    assert read_sheet(_png(np.full((800, 900, 3), 255, np.uint8)), _sheet()[1]) is None  # no grid


def test_numbers_and_letters_in_the_cells_are_not_headers():
    png, texts, edges = _sheet()
    texts += [_text(str(n), edges[1] + 20, _row(n + 3)) for n in range(1, 12)] + [_text('B', edges[4] + 9, _row(5))]
    assert abs(find_cell(png, texts, Cell(row=7, column='B')).center[1] - _row(7)) <= 1


def test_texts_below_each_other_are_not_a_grid_line():
    png, texts, edges = _sheet()
    screen = cv2.imdecode(np.frombuffer(png, np.uint8), 1)
    for row in range(1, 21):
        cv2.line(screen, (edges[1] + 50, _row(row) - 9), (edges[1] + 50, _row(row) + 9), (0, 0, 0))
    box = find_cell(_png(screen), texts, Cell(row=7, column='B')).box
    assert abs(box[0] - edges[1]) <= 1 and abs(box[2] - edges[2]) <= 1


NAMES = ('one.raw', 'two.raw', 'three.raw', 'four.raw')


def _table(names=NAMES, wide=0):
    """A table without grid lines: a gray header, and an empty column at the right."""
    screen = np.full((600, 900, 3), 255, np.uint8)
    screen[100:130, 50:800] = 225
    texts = [_text('Name', 76, 115), _text('Size', 276, 115), _text('Tag', 452 + wide, 115)]
    for row, name in enumerate(names):
        y = 145 + 30 * row
        texts += [_text(name, 60 + 4 * len(name), y), _text(f'{row} KB', 276, y)]
    return _png(screen), texts


def test_a_cell_of_a_table_is_below_its_header():
    assert find_cell(*_table(), Cell(row='three.raw', column='Tag')).center == (452, 205)
    assert find_cell(*_table(NAMES[1:], wide=70), Cell(row='three.raw', column='Tag')).center == (522, 175)
    assert find_cell(*_table(), Cell(row='five.raw', column='Tag')) is None


@pytest.mark.parametrize('twice', [('Tag', 300, 60), ('one.raw', 300, 300)])
def test_a_name_that_is_there_twice_is_an_error(twice):
    png, texts = _table()
    with pytest.raises(AmbiguousCellError):
        find_cell(png, [*texts, _text(*twice)], Cell(row='one.raw', column='Tag'))


def _recorded(tmp_path, png, texts, point):
    recorder = PlaybookRecorder(tmp_path / 'p.yml')
    recorder.record_click(png, *point, 'it')
    assert recorder.unclear
    recorder.use_texts(png, texts)
    return parse_playbook(recorder.finalize()).actions


def test_the_recorder_names_the_cell(tmp_path):
    png, texts, edges = _sheet()
    gate, click = _recorded(tmp_path, png, texts, (edges[3] + 10, _row(9)))
    assert click.target == Target(cell=Cell('9', 'D')) == gate.condition.exists
    assert '&id' not in (tmp_path / 'p.yml').read_text()


def test_the_recorder_names_the_cell_of_a_table(tmp_path):
    gate, click = _recorded(tmp_path, *_table(), (460, 205))
    assert click.target.cell == Cell('three.raw', 'Tag') and (click.target.offset.x, click.target.offset.y) == (8, 0)
    assert gate.condition.exists == Target(cell=Cell('three.raw', 'Tag'))


def test_without_a_header_the_text_in_the_line_is_used(tmp_path):
    png, texts = _table()
    _, click = _recorded(tmp_path, png, texts[3:], (460, 205))
    assert click.target.cell is None and click.target.text == r'^three\.raw$'


@pytest.mark.asyncio
async def test_the_resolver_finds_it(tmp_path, monkeypatch):
    png, texts, edges = _sheet()
    resolver = tr.MCPTargetResolver(tmp_path)

    async def call_tool(tool, params):
        assert tool == 'get_all_text'
        return {'all_text': texts}

    monkeypatch.setattr(resolver.mcp_client, 'call_tool', call_tool)
    screen = base64.b64encode(png).decode()
    match = await resolver.resolve_target(Target(cell=Cell(7, 'B')), screen, 1000, 0)
    assert abs(match.coordinates[0] - 1000 - (edges[1] + edges[2]) // 2) <= 1
    assert match.method == 'cell' and match.region[2:] == (WIDTHS[1], HEIGHT)
    assert await resolver.resolve_target(Target(cell=Cell(70, 'B')), screen) is None
    texts[:] = [_text('Tag', 100, 50), _text('Tag', 300, 50), _text('one', 50, 90)]
    with pytest.raises(tr.TargetResolutionError, match='2 times'):
        await resolver.resolve_target(Target(cell=Cell('one', 'Tag')), screen)


def test_the_playbook_format(tmp_path):
    path = tmp_path / 'p.yml'
    path.write_text('actions:\n  - click:\n      target: {cell: {row: 7, column: B}, offset: {x: 5}}\n')
    target = parse_playbook(path).actions[0].target
    assert target.cell == Cell('7', 'B') and target.offset.x == 5
    assert get_target_info(target) == {'cell': 'cell 7 / B'}
    assert converter.structure(serialize_target(target), Target).cell == target.cell
    stored = PlaybookApi._target_to_json(None, target)
    assert stored == {'cell': {'row': '7', 'column': 'B'}, 'offset': {'x': 5, 'y': 0, 'base': 'center'}}


@pytest.mark.parametrize('cell', [{'row': False, 'column': 'B'}, {'row': ' ', 'column': 'B'}])
def test_a_cell_needs_two_names(cell):
    with pytest.raises(ValueError):
        Cell(**cell)


def test_a_cell_is_not_combined_with_other_targets():
    with pytest.raises(ValueError, match='combined'):
        Target(cell=Cell('7', 'B'), text='Total')


def test_a_cell_can_hold_variables():
    resolver = VariableResolver.__new__(VariableResolver)
    resolver.replace_variables = lambda text, context: text.replace('{{ n }}', '12')
    target = Target(cell=Cell('{{ n }}', 'B'))
    assert resolver.resolve_target_variables(target, {}).cell == Cell('12', 'B')
    assert target.cell.row == '{{ n }}'
