"""find_icon answers a repeated search on an unchanged frame from its cache."""

import asyncio
import base64

import cv2
import numpy as np
import pytest
from adare_cv_server import server

find_icon = getattr(server.find_icon, 'fn', server.find_icon)


def _image(shade: int) -> str:
    return base64.b64encode(cv2.imencode('.png', np.full((20, 20, 3), shade, np.uint8))[1].tobytes()).decode()


ICON, SCREEN = _image(10), _image(20)


@pytest.fixture
def searches(monkeypatch):
    """Parameters of the searches that really ran; ``searches.result`` is what they return."""

    class Searches(list):
        result = {'locations': [(1, 2)], 'similarities': [0.9]}

    ran = Searches()
    monkeypatch.setattr(server, '_find_icon_verified', lambda *args: ran.append(args) or dict(ran.result))
    server._icon_cache.clear()
    yield ran
    server._icon_cache.clear()


def test_a_repeated_search_runs_once(searches):
    first = asyncio.run(find_icon(ICON, SCREEN))
    assert asyncio.run(find_icon(ICON, SCREEN)) == first == searches.result
    assert len(searches) == 1


@pytest.mark.parametrize(
    'change', [{'threshold': 0.5}, {'max_results': 1}, {'use_sift': False}, {'orb_min_matches': 3}]
)
def test_other_parameters_search_again(searches, change):
    asyncio.run(find_icon(ICON, SCREEN))
    asyncio.run(find_icon(ICON, SCREEN, **change))
    assert len(searches) == 2


def test_other_images_search_again(searches):
    for icon, screen in [(ICON, SCREEN), (SCREEN, ICON), (ICON, ICON)]:
        asyncio.run(find_icon(icon, screen))
    assert len(searches) == 3


def test_the_offset_is_applied_to_each_answer(searches):
    found = [asyncio.run(find_icon(ICON, SCREEN, *offset))['locations'] for offset in [(10, 20), (0, 0), (5, 5)]]
    assert found == [[(11, 22)], [(1, 2)], [(6, 7)]]
    assert len(searches) == 1


def test_an_error_is_not_kept(searches):
    searches.result = {'error': 'out of memory', 'locations': []}
    asyncio.run(find_icon(ICON, SCREEN))
    assert asyncio.run(find_icon(ICON, SCREEN))['error'] == 'out of memory'
    assert len(searches) == 2


def test_the_same_searches_at_once_share_one_run(searches):
    async def both():
        return await asyncio.gather(find_icon(ICON, SCREEN), find_icon(ICON, SCREEN))

    first, second = asyncio.run(both())
    assert first == second and len(searches) == 1
