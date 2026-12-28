"""A recorded click has to be repeated at the clicked point: crop, offset and lookalikes."""

import importlib.util
import json
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from adare.backend.experiment.target_resolver import MCPTargetResolver
from adare.backend.experiment.vlm.crop_check import LOOKALIKE, SIMILAR, choose_crop
from adare.backend.experiment.vlm.exceptions import PlaybookRecordingError
from adare.backend.experiment.vlm.recorder import PlaybookRecorder
from adare.backend.experiment.vlm.replay import _recrop
from adare.backend.experiment.vlm.text_target import read_reliably, usable_texts
from adare.types.playbook import ClosestToStrategy, Offset, Target, parse_playbook

pytestmark = pytest.mark.unit

_path = Path(__file__).parents[4] / 'scripts' / 'drawn_ui.py'
_spec = importlib.util.spec_from_file_location('drawn_ui', _path)
drawn_ui = sys.modules['drawn_ui'] = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(drawn_ui)


@pytest.fixture(scope='module')
def ui():
    return drawn_ui.draw()


def _center(box):
    left, top, right, bottom = box
    return left + (right - left) // 2, top + (bottom - top) // 2


def _recorded(tmp_path, png, point, **options):
    recorder = PlaybookRecorder(tmp_path / 'p.play.yaml')
    recorder.record_click(png, *point, 'it', **options)
    return parse_playbook(recorder.finalize()).actions[1].target, json.loads(recorder.meta_path.read_text())['steps'][1]


@pytest.mark.parametrize('point', [(900, 500), (24, 1058), (1895, 1060), (1905, 12), (0, 0), (1919, 1079)])
def test_the_offset_leads_from_the_center_of_the_crop_to_the_click(tmp_path, ui, point):
    target, meta = _recorded(tmp_path, ui.png(), point)
    x, y = _center(meta['crop_box'])
    offset = target.offset or Offset()
    assert (x + offset.x, y + offset.y) == point
    with Image.open(tmp_path / 'img' / target.image) as image:
        left, top, right, bottom = meta['crop_box']
        assert image.size == (right - left, bottom - top)


def test_a_click_that_is_the_center_needs_no_offset(tmp_path, ui):
    target, meta = _recorded(tmp_path, ui.png(), _center(ui.widgets['Open Case']))
    assert target.offset is None and target.strategy is None
    assert meta['lookalike'] < 0.9


def test_a_grounded_box_is_the_smallest_crop(tmp_path, ui):
    box = ui.widgets['desktop icon 3']
    target, meta = _recorded(tmp_path, ui.png(), _center(box), bbox=box)
    assert meta['crop_box'] == list(box)
    assert target.offset is None


def test_a_crop_grows_until_only_one_place_looks_like_it(ui):
    """The checkboxes are all alike, their labels are not."""
    crop = choose_crop(ui.png(), _center(ui.widgets['checkbox 5']))
    assert crop.unique and not crop.copies
    assert crop.box[2] - crop.box[0] > 64


def test_of_equal_places_the_recorded_one_is_clicked(tmp_path, ui):
    point = _center(ui.widgets['cell 5'])
    target, meta = _recorded(tmp_path, ui.png(), point)
    assert isinstance(target.strategy, ClosestToStrategy)
    assert (target.strategy.x, target.strategy.y) == _center(meta['crop_box'])
    gate = parse_playbook(tmp_path / 'p.play.yaml').actions[0]
    assert gate.condition.exists.strategy == target.strategy  # waits for this one, not for any of them
    # The next row must not overlap so much that a search reports only one of them
    left, top, right, bottom = meta['crop_box']
    assert (bottom - top) // 2 < 44
    assert right - left >= 160  # both ends of the cell, so that the crop cannot slide along it


def test_an_empty_screen_is_recorded_too(tmp_path):
    png = cv2.imencode('.png', np.full((600, 800, 3), 90, np.uint8))[1].tobytes()
    target, _ = _recorded(tmp_path, png, (300, 200))
    assert isinstance(target.strategy, ClosestToStrategy)


def test_an_unreadable_screenshot_is_a_recording_error(tmp_path):
    with pytest.raises(PlaybookRecordingError, match='decode'):
        PlaybookRecorder(tmp_path / 'p.yml').record_click(b'no picture', 1, 1, 'it')


@pytest.mark.parametrize('point', [(300, 200), (30, 1060), (1900, 500)])
@pytest.mark.parametrize('offset', [None, Offset(x=-12, y=7)])
def test_self_heal_keeps_the_offset_of_the_target(tmp_path, ui, point, offset):
    path = tmp_path / 'step.png'
    Image.new('RGB', (64, 64)).save(path)
    _recrop(ui.png(), point, Target(image='step.png', offset=offset), path)
    crop = cv2.imread(str(path))
    x, y = point[0] - (offset.x if offset else 0), point[1] - (offset.y if offset else 0)
    height, width = crop.shape[:2]
    shown = ui.screen[y - height // 2 : y + height // 2, x - width // 2 : x + width // 2]
    assert np.array_equal(shown, crop)
    assert max(height, width) <= 64


def test_self_heal_keeps_the_old_image_if_no_crop_is_possible(tmp_path, ui):
    path = tmp_path / 'step.png'
    Image.new('RGB', (64, 64)).save(path)
    before = path.read_bytes()
    with pytest.raises(ValueError, match='no usable crop'):
        _recrop(ui.png(), (3, 500), Target(image='step.png'), path)
    assert path.read_bytes() == before


def test_the_evidence_of_a_match_names_the_runner_up():
    from adare.backend.experiment.target_resolver import TargetMatch

    chosen = TargetMatch((5, 5), 0.98123, 'image', size=(20, 10), found_by='verified')
    others = [TargetMatch((50, 5), 0.8, 'image'), TargetMatch((90, 5), 0.91, 'image')]
    assert MCPTargetResolver._evidence(chosen, [chosen, *others]) == {
        'similarity': 0.9812,
        'found_by': 'verified',
        'size': [20, 10],
        'candidates': 3,
        'runner_up': 0.91,
    }
    text = TargetMatch((5, 5), 1.0, 'text', text='OK')
    assert MCPTargetResolver._evidence(text, [text]) == {'similarity': 1.0, 'text': 'OK', 'candidates': 1}


def _text(text, x, y, **more):
    return {'text': text, 'x': x, 'y': y, 'width': 8 * len(text), 'height': 20, 'confidence': 0.99, **more}


def _recorded_with(tmp_path, ui, name, texts):
    recorder = PlaybookRecorder(tmp_path / 'p.play.yaml')
    recorder.record_click(ui.png(), *_center(ui.widgets[name]), name)
    if recorder.unclear:
        recorder.use_texts(ui.png(), texts)
    return parse_playbook(recorder.finalize()).actions


def test_an_empty_cell_is_found_from_the_text_in_its_line(tmp_path, ui):
    x, y = _center(ui.widgets['cell 5'])
    gate, click = _recorded_with(tmp_path, ui, 'cell 5', [_text('file 159.raw', x - 600, y), _text('Close', x, y + 90)])
    assert click.target.text == r'^file 159\.raw$' and click.target.text_match.mode == 'regex'
    assert (click.target.offset.x, click.target.offset.y) == (600, 0)
    assert click.target.image is None and click.target.strategy is None
    assert gate.condition.exists.text == click.target.text


def _rows(selected=None):
    """A list of files whose names differ in two digits."""
    screen = np.full((400, 700, 3), 255, np.uint8)
    names = ['note_122.txt', 'note_159.txt', 'note_196.txt', 'note_233.txt']
    for n, name in enumerate(names):
        if n == selected:
            screen[60 + 52 * n : 104 + 52 * n, 20:680] = 224
        cv2.putText(screen, name, (100, 88 + 52 * n), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (70, 70, 70), 1, cv2.LINE_AA)
    return cv2.imencode('.png', screen)[1].tobytes(), [_text(name, 158, 82 + 52 * n) for n, name in enumerate(names)]


def test_a_fairly_similar_place_is_enough_to_use_the_text_on_the_target(tmp_path):
    """A highlighted row looks less like its image than the next row does."""
    png, texts = _rows()
    crop = choose_crop(png, (158, 134))
    assert SIMILAR <= crop.lookalike < LOOKALIKE and crop.unclear and not crop.ambiguous
    recorder = PlaybookRecorder(tmp_path / 'p.play.yaml')
    recorder.record_click(png, 158, 134, 'file')
    recorder.use_texts(png, texts)
    assert parse_playbook(recorder.finalize()).actions[1].target.text == r'^note_159\.txt$'


def test_a_fairly_similar_place_is_no_reason_for_text_beside_it(tmp_path):
    png, texts = _rows()
    recorder = PlaybookRecorder(tmp_path / 'p.play.yaml')
    recorder.record_click(png, 158, 134, 'file')
    recorder.use_texts(png, [{**texts[1], 'x': 400}])
    assert parse_playbook(recorder.finalize()).actions[1].target.image


def test_a_unique_image_stays(tmp_path, ui):
    x, y = _center(ui.widgets['OK'])
    _, click = _recorded_with(tmp_path, ui, 'OK', [_text('OK', x, y)])
    assert click.target.image and not click.target.text


@pytest.mark.parametrize(
    'texts',
    [
        [],
        [('file 1.raw', 0, {'confidence': 0.5})],  # badly read
        [('file 1.raw', 0, {}), ('File 1.raw', 200, {})],  # twice on the screen
        [('changed 10:42', 0, {})],
        [('12 KB', 0, {})],
        [('file', 0, {}), ('1.raw', 0, {'x': 640})],  # one line, read in two pieces
        [('file 1.raw', 44, {})],  # another row
    ],
)
def test_no_text_is_better_than_one_that_can_mislead(tmp_path, ui, texts):
    x, y = _center(ui.widgets['cell 5'])
    texts = [_text(text, **{'x': x - 600, 'y': y + dy, **more}) for text, dy, more in texts]
    _, click = _recorded_with(tmp_path, ui, 'cell 5', texts)
    assert click.target.image and not click.target.text


@pytest.mark.asyncio
async def test_a_text_has_to_be_read_the_same_twice(ui):
    screens = []

    async def read(png):
        screens.append(png)
        if len(screens) == 1:
            return [_text('file 1.raw', 500, 300), _text('Close', 700, 300)]
        return [_text('file l.raw', 463, 277), _text('Close', 663, 277)]

    texts = await read_reliably(read, ui.png())
    assert [text['confidence'] for text in texts] == [0.0, 0.99]
    assert usable_texts(texts) == texts[1:]


def _icons():
    """Equal icons in a row, 113 pixels apart, with their names below."""
    screen = np.full((400, 900, 3), 255, np.uint8)
    names = ['one.txt', 'two.txt', 'three.txt', 'four.txt', 'five.txt']
    for n in range(len(names)):
        cv2.rectangle(screen, (100 + 113 * n - 18, 77), (100 + 113 * n + 18, 123), (120, 120, 120), 2)
    return cv2.imencode('.png', screen)[1].tobytes(), [_text(name, 100 + 113 * n, 139) for n, name in enumerate(names)]


def test_an_icon_is_found_by_the_name_below_it(tmp_path):
    png, texts = _icons()
    texts.append(_text('Recent', 30, 100))  # the menu beside it is in the same line
    recorder = PlaybookRecorder(tmp_path / 'p.play.yaml')
    recorder.record_click(png, 326, 100, 'file')
    recorder.use_texts(png, texts)
    target = parse_playbook(recorder.finalize()).actions[1].target
    assert target.text == r'^three\.txt$' and (target.offset.x, target.offset.y) == (0, -39)


@pytest.mark.parametrize('covered', [False, True])
def test_an_icon_whose_name_is_covered_is_found_by_its_position(tmp_path, covered):
    """What sets it apart from the other icons is the message over the names, which is gone in a moment."""
    png, texts = _icons()
    screen = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
    cv2.rectangle(screen, (40, 126), (860, 154), (60, 60, 60), -1)
    cv2.putText(screen, 'trash', (190, 145), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
    png = cv2.imencode('.png', screen)[1].tobytes()
    recorder = PlaybookRecorder(tmp_path / 'p.play.yaml')
    recorder.record_click(png, 326, 100, 'file')
    recorder.use_texts(png, [_text('trash', 210, 140)] if covered else texts)
    target = parse_playbook(recorder.finalize()).actions[1].target
    if covered:
        assert target.image and (target.strategy.x, target.strategy.y) == (326, 100)
    else:
        assert target.text == r'^three\.txt$'


def test_names_side_by_side_in_a_grid_are_not_one_line(tmp_path):
    names = [_text(name, x, 139, width=86, height=29) for name, x in (('log_1.txt', 213), ('log_2.txt', 326))]
    assert usable_texts(names) == names
    split = [_text('log', 200, 139, width=30, height=20), _text('file', 238, 139, width=30, height=20)]
    assert usable_texts(split) == []  # one name, read in two parts


def test_an_empty_place_has_no_name_below(tmp_path):
    png, texts = _icons()
    recorder = PlaybookRecorder(tmp_path / 'p.play.yaml')
    recorder.record_click(png, 326, 170, 'nothing')
    recorder.use_texts(png, [_text('three.txt', 326, 210)])
    assert not parse_playbook(recorder.finalize()).actions[1].target.text


def test_an_empty_place_is_found_from_something_near_it(tmp_path):
    """Clicking into an empty document: a picture of it is white, and no search finds that."""
    screen = np.full((800, 1200, 3), 255, np.uint8)
    cv2.putText(screen, 'New Document', (520, 60), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (40, 40, 40), 2, cv2.LINE_AA)
    cv2.putText(screen, 'Far away', (20, 780), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (40, 40, 40), 2, cv2.LINE_AA)
    crop = choose_crop(cv2.imencode('.png', screen)[1].tobytes(), (600, 420))
    assert crop.unique and not crop.empty and crop.box[3] < 130
    assert (crop.center[0] + crop.offset[0], crop.center[1] + crop.offset[1]) == (600, 420)


def test_a_blank_screen_has_nothing_to_start_from():
    blank = cv2.imencode('.png', np.full((400, 600, 3), 255, np.uint8))[1].tobytes()
    assert not choose_crop(blank, (300, 200)).unique


def _scrolled(tmp_path, before):
    png, texts = _rows()
    recorder = PlaybookRecorder(tmp_path / 'p.play.yaml')
    recorder.record_scroll('down', 8, 'scroll down', before)
    recorder.record_click(png, 158, 134, 'file')
    recorder.use_texts(png, texts)
    return parse_playbook(recorder.finalize()).actions[0]


def test_a_scroll_that_brought_the_target_into_view_looks_for_it(tmp_path):
    empty = cv2.imencode('.png', np.full((400, 700, 3), 255, np.uint8))[1].tobytes()
    assert _scrolled(tmp_path, empty).until.text == r'^note_159\.txt$'


def test_a_scroll_with_the_target_in_view_stays(tmp_path):
    assert _scrolled(tmp_path, _rows()[0]).until is None
