"""Center and size of the boxes that the matchers return, on screens where both are known."""

import cv2
import numpy as np
import pytest
from adare_cv_server.feature_matching import CannyEdgeMatcher, MultiScaleTemplateMatcher, SIFTMatcher
from adare_cv_server.image_processing import HomographyCalculator
from adare_cv_server.scale_search import ScaleMatch, best_matches, scaled_size


def _png(img: np.ndarray) -> bytes:
    return cv2.imencode('.png', img)[1].tobytes()


def _icon() -> np.ndarray:
    icon = np.full((60, 80, 3), (200, 140, 60), np.uint8)
    cv2.circle(icon, (40, 30), 22, (30, 60, 200), -1)
    cv2.line(icon, (8, 50), (70, 8), (10, 10, 10), 2)
    cv2.putText(icon, 'Ag', (24, 42), 0, 0.9, (255, 255, 0), 2)
    return icon


def _screen_with(icon: np.ndarray, x: int, y: int) -> bytes:
    screen = np.full((400, 500, 3), (200, 140, 60), np.uint8)  # the background of the icon
    screen[y : y + icon.shape[0], x : x + icon.shape[1]] = icon
    return _png(screen)


def test_a_place_that_several_scales_match_gets_the_box_of_the_best_one():
    """It used to get the box of the last scale that was tested."""
    matches = [
        ScaleMatch((50, 50), 0.95, 1.0, (40, 40)),
        ScaleMatch((50, 50), 0.82, 1.5, (60, 60)),  # overlaps too little to be suppressed
        ScaleMatch((200, 50), 0.90, 1.0, (40, 40)),
        ScaleMatch((200, 50), 0.85, 1.1, (44, 44)),  # suppressed
    ]
    found = best_matches(matches, 'test', 'test', 0.9, 0.8)
    assert found.locations == [(50, 50), (200, 50), (50, 50)]
    assert found.sizes == [(40, 40), (40, 40), (60, 60)]
    assert found.scales == [1.0, 1.0, 1.5]


@pytest.mark.parametrize('scale', [1.0, 0.8])
def test_the_canny_box_is_not_a_pixel_too_small(scale):
    """The scales were 0.7999... and 0.9999..., which cut the icon to 63x47 and 79x59."""
    icon = _icon()
    size = round(80 * scale), round(60 * scale)
    shown = cv2.resize(icon, size, interpolation=cv2.INTER_AREA)
    found = CannyEdgeMatcher.find_icon_locations(_screen_with(shown, 100, 120), _png(icon), fallback_threshold=0.5)
    assert found.sizes[0] == size
    assert found.locations[0] == (100 + size[0] // 2, 120 + size[1] // 2)


@pytest.mark.parametrize('threads', ['1', '4'])
@pytest.mark.parametrize('scale', [1.0, 0.95])
def test_a_smooth_icon_is_not_found_at_the_scale_before_its_own(monkeypatch, scale, threads):
    """0.95 of the size was similar enough (> 0.95) to end the search before the real size was tried."""
    monkeypatch.setenv('ADARE_CV_THREADS', threads)
    icon = np.full((40, 40, 3), (200, 200, 200), np.uint8)
    cv2.circle(icon, (20, 20), 14, (30, 60, 100), -1)
    size = round(40 * scale)
    shown = cv2.resize(icon, (size, size), interpolation=cv2.INTER_LINEAR)
    found = MultiScaleTemplateMatcher.find_icon_locations(_screen_with(shown, 100, 120), _png(icon))
    assert (found.locations[0], found.sizes[0]) == ((100 + size // 2, 120 + size // 2), (size, size))


def test_a_float_error_does_not_cost_a_pixel():
    assert 180 * 0.35 < 63
    assert scaled_size((180, 100), 0.35, (400, 400), 10) == (35, 63)


@pytest.mark.parametrize('scale', [1.0, 1.5, 2.0])
def test_a_key_point_match_has_the_scale_of_the_shown_icon(scale):
    icon = _icon()
    shown = cv2.resize(icon, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
    found = SIFTMatcher.find_icon_locations(_screen_with(shown, 100, 120), _png(icon))
    assert found.locations[0] == pytest.approx((100 + 40 * scale, 120 + 30 * scale), abs=3)
    assert found.scales == pytest.approx([scale], rel=0.07)


@pytest.mark.parametrize(
    ('corners', 'expected'),
    [
        ([(10, 10), (90, 10), (90, 70), (10, 70)], 2.0),
        ([(10, 10), (52, 10), (52, 41), (10, 41)], 1.0),  # 1.04: within the precision of key points
        ([(10, 10), (90, 10), (90, 40), (10, 40)], 1.0),  # twice as wide, but not higher
        ([(10, 10), (90, 70), (90, 10), (10, 70)], 1.0),  # crossed
        ([(10, 10), (11, 10), (11, 11), (10, 11)], 1.0),  # nearly a point
    ],
    ids=['twice as large', 'own size', 'distorted', 'crossed', 'collapsed'],
)
def test_only_a_clear_copy_of_the_icon_changes_the_scale(corners, expected):
    assert HomographyCalculator._scale(np.float32(corners), 40, 30) == pytest.approx(expected)


def test_the_template_box_is_the_shown_icon():
    icon = _icon()
    shown = cv2.resize(icon, None, fx=1.5, fy=1.5, interpolation=cv2.INTER_LINEAR)
    found = MultiScaleTemplateMatcher.find_icon_locations(_screen_with(shown, 100, 120), _png(icon))
    assert (found.locations[0], found.sizes[0]) == ((160, 165), (120, 90))
