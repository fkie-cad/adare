"""Equal copies of an icon are known by their picture, not by their score."""

import base64

import cv2
import numpy as np
import pytest
from adare_cv_server import server
from adare_cv_server.copies import add_equal_copies
from icon_test_set import desktop, folder, png, show

SIZE = [48, 48]
PLACES = [(400, 300), (100, 100), (250, 100)]


def _equal(screen: np.ndarray, places: list[tuple[int, int]], mask: np.ndarray | None = None) -> list[int]:
    found = {
        'locations': [(x + 24, y + 24) for x, y in places],
        'sizes': [SIZE] * len(places),
        'similarities': [1.0] + [0.95] * (len(places) - 1),
    }
    return add_equal_copies(found, screen, mask)['equal_to_best']


def _screen(*icons: np.ndarray) -> np.ndarray:
    screen = desktop()
    for icon, place in zip(icons, PLACES, strict=True):
        show(screen, icon, place)
    return screen


def test_copies_are_equal_although_their_scores_differ():
    plus = folder('plus')
    assert _equal(_screen(plus, plus, plus), PLACES, plus[:, :, 3]) == [0, 1, 2]


def test_another_badge_is_another_picture():
    plus, arrow = folder('plus'), folder('arrow')
    assert _equal(_screen(plus, arrow, plus), PLACES, plus[:, :, 3]) == [0, 2]


def test_a_dimmed_icon_is_another_picture():
    plus = folder('plus')
    dimmed = plus.copy()
    dimmed[:, :, :3] = dimmed[:, :, :3] // 2 + 120
    assert _equal(_screen(plus, dimmed, plus), PLACES, plus[:, :, 3]) == [0, 2]


def test_what_is_behind_a_transparent_icon_does_not_count():
    plus, screen = folder('plus'), desktop()
    screen[:200, :200] = (30, 160, 90)
    for place in PLACES:
        show(screen, plus, place)
    assert _equal(screen, PLACES, plus[:, :, 3]) == [0, 1, 2]


def test_a_match_may_be_two_pixels_off():
    plus, (first, second, third) = folder('plus'), PLACES
    screen = _screen(plus, plus, plus)
    assert _equal(screen, [first, (second[0] + 2, second[1] - 1), third], plus[:, :, 3]) == [0, 1, 2]


def test_a_place_over_the_edge_of_the_screen_is_no_copy():
    plus = folder('plus')
    assert _equal(_screen(plus, plus, plus), [PLACES[0], (-20, 100), PLACES[2]], plus[:, :, 3]) == [0, 2]


def test_nothing_found_stays_as_it_is():
    assert add_equal_copies({'locations': []}, desktop(), None) == {'locations': []}


@pytest.mark.parametrize('find', [server._find_icon_sync, server._find_icon_verified])
def test_both_searches_name_the_copies(find):
    icon, screen = folder('plus'), desktop()
    for place in PLACES:
        show(screen, icon, place)
    cv2.line(screen, (120, 90), (140, 99), (0, 0, 0), 1)  # touches the surroundings of one copy only
    images = [base64.b64encode(png(image)).decode() for image in (icon, screen)]
    found = find(*images, 0, 0, 0.7, 50, True, 4, 0.8, True, 2, 10, 80.0)
    centers = {tuple(found['locations'][i]) for i in found['equal_to_best']}
    assert len(centers) == 3
    for x, y in PLACES:
        assert any(abs(x + 24 - cx) <= 2 and abs(y + 24 - cy) <= 2 for cx, cy in centers)
