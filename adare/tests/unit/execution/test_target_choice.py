"""The picture of a recorded click is one that a search finds at the click."""

import asyncio

import cv2
import numpy as np
import pytest

from adare.backend.experiment.vlm.effect_choice import ScreenSearch
from adare.backend.experiment.vlm.recorder import PlaybookRecorder
from adare.types.playbook import parse_playbook

POINT = (326, 200)


def _screen(copies: int) -> bytes:
    """Icons in a row, their names covered by a message."""
    screen = np.full((600, 900, 3), 255, np.uint8)
    for n in range(copies):
        x = 326 + 113 * n
        cv2.rectangle(screen, (x - 18, 177), (x + 18, 223), (120, 120, 120), 2)
        cv2.line(screen, (x - 10, 190), (x + 8, 210), (90, 90, 90), 2)
    cv2.rectangle(screen, (40, 226), (860, 254), (60, 60, 60), -1)
    return cv2.imencode('.png', screen)[1].tobytes()


def _decode(png: bytes):
    return cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)


def _search(trap: bool, read=None) -> ScreenSearch:
    """Finds exact copies. With *trap*, a picture that shows the dark message is found only at the edge of the screen."""

    async def places(screen, picture):
        image = _decode(picture)
        height, width = image.shape[:2]
        if trap and (image.max(axis=2) < 70).any():
            return [(20, 20, 0.92)]
        rows, columns = np.nonzero(cv2.matchTemplate(_decode(screen), image, cv2.TM_CCOEFF_NORMED) > 0.999)
        return [(int(x) + width // 2, int(y) + height // 2, 0.95) for x, y in zip(columns, rows, strict=True)]

    return ScreenSearch(read_texts=read, places=places)


def _record(folder, png: bytes, search: ScreenSearch):
    recorder = PlaybookRecorder(folder / 'p.play.yaml')
    recorder.record_click(png, *POINT, 'file')
    proven = asyncio.run(recorder.settle_targets(png, search))
    gate, click = parse_playbook(recorder.finalize()).actions
    assert gate.condition.exists.image == click.target.image
    return proven, click.target, cv2.imread(str(folder / 'img' / click.target.image)), recorder._meta[-1]


@pytest.mark.parametrize('copies', [1, 4])
def test_a_picture_that_is_found_elsewhere_is_exchanged(tmp_path, copies):
    proven, target, picture, meta = _record(tmp_path, _screen(copies), _search(trap=True))
    assert proven and picture.min() > 70  # nothing of the message
    left, top, right, bottom = meta['crop_box']
    offset = (target.offset.x, target.offset.y)
    assert ((left + right) // 2 + offset[0], (top + bottom) // 2 + offset[1]) == POINT
    if copies > 1:  # the others look the same
        assert (target.strategy.x, target.strategy.y) == ((left + right) // 2, (top + bottom) // 2)
    else:
        assert target.strategy is None


def test_a_picture_that_is_found_at_its_place_stays(tmp_path):
    png = _screen(1)
    _, _, before, _ = _record(tmp_path, png, ScreenSearch())
    proven, _, after, _ = _record(tmp_path, png, _search(trap=False))
    assert proven and np.array_equal(before, after)


def test_a_click_that_no_picture_leads_to_is_reported(tmp_path):
    async def elsewhere(_screen, _picture):
        return [(20, 20, 0.92)]

    proven, target, _, meta = _record(tmp_path, _screen(1), ScreenSearch(places=elsewhere))
    assert not proven and meta['not_found_again'] == [target.image]


def test_a_better_match_elsewhere_wins_the_replay(tmp_path):
    async def also_elsewhere(_screen, _picture):
        return [(20, 20, 0.95), (*POINT, 0.95)]

    assert not _record(tmp_path, _screen(1), ScreenSearch(places=also_elsewhere))[0]


def test_a_search_that_fails_changes_nothing(tmp_path):
    async def broken(_screen, _picture):
        return None

    assert _record(tmp_path, _screen(1), ScreenSearch(places=broken))[0]
