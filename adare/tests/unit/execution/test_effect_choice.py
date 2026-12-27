"""The generated check of a step has to fail on the screen before the step."""

import asyncio

import cv2
import numpy as np
import pytest

from adare.backend.experiment.vlm.effect_choice import ScreenSearch, choose_check
from adare.backend.experiment.vlm.effect_verify import effect_crops

pytestmark = pytest.mark.unit

W, H = 1280, 800
NAMES = ('note_1.txt', 'note_2.txt', 'note_3.txt', 'note_4.txt')


def screen(selected=None, status='', names=NAMES) -> bytes:
    """A list of files with a highlighted row and a line that says which one is selected."""
    image = np.full((H, W, 3), 250, np.uint8)
    for i, name in enumerate(names):
        y = 200 + 60 * i
        if i == selected:
            cv2.rectangle(image, (200, y - 26), (1000, y + 26), (215, 215, 215), -1)
        cv2.putText(image, name, (230, y + 8), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (30, 30, 30), 2)
    if status:
        cv2.putText(image, status, (600, 608), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (30, 30, 30), 2)
    return cv2.imencode('.png', image)[1].tobytes()


def reads(before, before_texts, after_texts):
    async def read(png):
        height, width = cv2.imdecode(np.frombuffer(png, np.uint8), 0).shape
        if (width, height) != (W, H):  # shifted by the second reading, or a crop
            moved = (W - width, H - height)
            texts = after_texts if moved == (37, 23) else []
            return [{**text, 'x': text['x'] - moved[0], 'y': text['y'] - moved[1]} for text in texts]
        return before_texts if png == before else after_texts

    return read


def text(line, x=700, y=600, width=300, height=24, confidence=0.97):
    return {'text': line, 'x': x, 'y': y, 'width': width, 'height': height, 'confidence': confidence}


def choose(before, after, **options):
    return asyncio.run(choose_check(before, after, after, **options))


async def _found_everywhere(_screen, _picture):
    return True


def _found_on(*screens):
    async def shows(png, _picture):
        return png in screens

    return shows


def test_a_picture_that_is_only_there_after_the_step():
    before, after = screen(), screen(1)
    check = choose(before, after, search=ScreenSearch(shows=_found_on(after)))
    assert check.crop and check.pattern is None and check.reason is None


def test_a_picture_that_was_there_before_is_no_check():
    check = choose(screen(), screen(1), search=ScreenSearch(shows=_found_everywhere))
    assert check.crop is None and 'before the step' in check.reason


def test_a_picture_that_cannot_be_found_again_is_no_check():
    check = choose(screen(), screen(1), search=ScreenSearch(shows=_found_on()))
    assert check.crop is None and 'not found where' in check.reason


def test_which_row_is_selected_is_told_by_the_new_text():
    """The rows look alike; the status line names the right one. Its size changes, two digits are new."""
    before, after = screen(0, '"note_1.txt" selected (4 bytes)'), screen(1, '"note_2.txt" selected (7 bytes)')
    read = reads(before, [text('"note_1.txt" selected (4 bytes)')], [text('"note_2.txt" selected (7 bytes)')])
    check = choose(before, after, about=['note_2.txt'], search=ScreenSearch(read, _found_everywhere))
    assert check.pattern == r'.?note_2\.txt.?\s*selected' and check.crop is None


@pytest.mark.parametrize(
    ('line', 'options'),
    [
        ('Today, 19:08', {}),  # something else tomorrow
        ('14 items', {}),
        ('"note_1.txt" selected', {}),  # was there
        ('Open the folder', {'hovered': (700, 590)}),  # a tooltip
        ('Open the folder', {'confidence': 0.5}),
        ('Open the folder', {'y': 400}),  # nothing changed there, it was only read differently
    ],
)
def test_texts_that_prove_nothing(line, options):
    hovered = options.pop('hovered', None)
    before, after = screen(0, '"note_1.txt" selected'), screen(1, line)
    read = reads(before, [text('"note_1.txt" selected')], [text(line, **options)])
    check = choose(before, after, hovered=hovered, search=ScreenSearch(read, _found_everywhere))
    assert check.pattern is None and check.reason


def test_a_picture_with_a_time_in_it_is_no_check():
    async def read(_png):
        return [text('Today, 19:08')]

    after = screen(1)
    check = choose(screen(), after, search=ScreenSearch(read, _found_on(after)))
    assert check.crop is None and 'time' in check.reason


def test_the_border_of_a_picture_cuts_no_text():
    """A whole list is new: a picture of a part of it holds whole lines, the next ones may be others in a replay."""
    image = np.full((H, W, 3), 250, np.uint8)
    empty = cv2.imencode('.png', image)[1].tobytes()
    for i in range(16):
        cv2.putText(image, f'{i} Report', (230, 150 + 29 * i), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (30, 30, 30), 2)
    after = cv2.imencode('.png', image)[1].tobytes()
    crops = effect_crops(empty, after, after).crops
    assert crops
    for crop in crops:
        left, top, right, bottom = crop.box
        for row in (top, bottom - 1):
            assert image[row, left:right].min() > 200, f'{crop.box} cuts a line at {row}'
