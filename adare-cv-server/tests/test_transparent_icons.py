"""Transparent icons in the template stages: only pixels that the icon covers are compared."""

import cv2
import numpy as np
import pytest
from adare_cv_server.feature_matching import MultiScaleTemplateMatcher, TemplateMatcher, _resize_masked
from adare_cv_server.image_processing import FeatureMatchingResult, ImageDecoder


def _png(img: np.ndarray) -> bytes:
    return cv2.imencode('.png', img)[1].tobytes()


def _icon(hidden_color: int = 0, shadow: bool = True) -> np.ndarray:
    """A 40x40 disc with a soft shadow; *hidden_color* is stored in the fully transparent pixels."""
    icon = np.full((40, 40, 4), (hidden_color, hidden_color, hidden_color, 0), np.uint8)
    if shadow:
        cv2.circle(icon, (20, 20), 18, (0, 0, 0, 60), -1)
    cv2.circle(icon, (20, 20), 14, (30, 60, 200, 255), -1)
    cv2.circle(icon, (15, 15), 4, (250, 250, 250, 255), -1)
    cv2.line(icon, (12, 28), (28, 12), (10, 10, 10, 255), 2)
    return icon


def _screen(icon: np.ndarray, x: int, y: int, size: int = 40) -> np.ndarray:
    """A screen with uniform areas and a striped one, on which the blended *icon* is shown."""
    screen = np.full((240, 320, 3), 235, np.uint8)
    screen[:, 160:] = np.where(np.arange(160) // 5 % 2, 40, 210)[None, :, None]
    alpha = icon[:, :, 3:].astype(np.float32) / 255
    color = cv2.resize(icon[:, :, :3] * alpha, (size, size), interpolation=cv2.INTER_AREA)
    alpha = cv2.resize(alpha, (size, size), interpolation=cv2.INTER_AREA)[:, :, None]
    region = screen[y : y + size, x : x + size]
    region[:] = np.rint(color + region * (1 - alpha))
    return screen


def _find(matcher, screen: np.ndarray, icon: np.ndarray) -> FeatureMatchingResult:
    shot, png = _png(screen), _png(icon)
    return matcher.find_icon_locations(shot, png, icon_mask=ImageDecoder.decode_images_with_alpha(shot, png)[2])


@pytest.mark.parametrize('x', [60, 220], ids=['on uniform background', 'on stripes'])
def test_the_template_stage_finds_a_transparent_icon(x):
    """One uniform place anywhere on the screen used to make this stage find nothing."""
    found = _find(TemplateMatcher, _screen(_icon(), x, 100), _icon())
    assert found.locations == [(x + 20, 120)]
    assert found.similarities[0] > 0.99  # the stripes shine through the shadow, which is not compared


def test_the_template_stage_does_not_find_an_absent_icon():
    empty = np.zeros((40, 40, 4), np.uint8)
    assert not _find(TemplateMatcher, _screen(empty, 60, 100), _icon()).success
    assert not _find(TemplateMatcher, np.full((100, 100, 3), 235, np.uint8), _icon()).success


@pytest.mark.parametrize('size', [40, 20, 60])
def test_colors_of_transparent_pixels_do_not_matter(size):
    results = []
    for hidden_color in (0, 255):
        icon = _icon(hidden_color, shadow=False)
        found = _find(MultiScaleTemplateMatcher, _screen(icon, 60, 100, size), icon)
        results.append((found.locations, found.similarities, found.sizes))
    assert results[0] == results[1]
    locations, _, sizes = results[0]
    assert locations[0] == (60 + size // 2, 100 + size // 2)
    assert sizes[0] == pytest.approx((size, size), abs=2)


@pytest.mark.parametrize('channels', [3, 4])
def test_a_single_colored_icon_is_found_nowhere(channels):
    """It used to match perfectly at every position, which kept the duplicate search busy for hours."""
    icon = np.full((20, 20, channels), 255, np.uint8)
    for matcher in (MultiScaleTemplateMatcher, TemplateMatcher):
        assert not _find(matcher, np.full((40, 60, 3), 235, np.uint8), icon).success


def test_resizing_keeps_the_color_at_the_border():
    gray, mask = np.full((40, 40), 255, np.uint8), np.zeros((40, 40), np.uint8)
    gray[5:33, 5:33], mask[5:33, 5:33] = 90, 255
    for size in (13, 26, 40, 57):
        icon, scaled_mask = _resize_masked(gray, mask, (size, size))
        assert set(np.unique(scaled_mask)) == {0, 255}
        assert set(np.unique(icon[scaled_mask > 0])) == {90}


def test_faint_pixels_are_not_in_the_mask():
    shot = _png(np.zeros((80, 80, 3), np.uint8))
    mask = ImageDecoder.decode_images_with_alpha(shot, _png(_icon()))[2]
    np.testing.assert_array_equal(mask, np.where(_icon()[:, :, 3] == 255, 255, 0))


def test_translucent_pixels_count_only_where_the_icon_has_little_else():
    alpha = np.zeros((20, 20), np.uint8)
    alpha[5:15, 5:15], alpha[8:12, 8:12] = 200, 255  # 84 translucent pixels, 16 opaque ones
    assert np.count_nonzero(ImageDecoder._opaque_pixels(alpha)) == 100
    alpha[6:14, 6:14] = 255  # 36 and 64
    assert np.count_nonzero(ImageDecoder._opaque_pixels(alpha)) == 64
    assert np.count_nonzero(ImageDecoder._opaque_pixels(alpha.astype(np.uint16) * 257)) == 64


def test_an_opaque_alpha_channel_is_no_mask():
    """Such an icon is compared exactly like the same icon without an alpha channel."""
    icon = np.dstack([_icon()[:, :, :3], np.full((40, 40), 255, np.uint8)])
    shot = _png(np.zeros((80, 80, 3), np.uint8))
    assert ImageDecoder.decode_images_with_alpha(shot, _png(icon))[2] is None
