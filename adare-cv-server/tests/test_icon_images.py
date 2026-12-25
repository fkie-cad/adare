"""Icon preparation (SVG, transparent padding, alpha mask) and the debug images of the Canny stage."""

import cv2
import numpy as np
import pytest
from adare_cv_server.exceptions import ImageDecodingError
from adare_cv_server.feature_matching import CannyEdgeMatcher
from adare_cv_server.image_processing import ImageDecoder


def _png(img: np.ndarray) -> bytes:
    return cv2.imencode('.png', img)[1].tobytes()


def _padded(width, height, left=5, top=7) -> np.ndarray:
    """A transparent 60x50 image with an opaque box."""
    img = np.zeros((50, 60, 4), np.uint8)
    img[top : top + height, left : left + width] = (10, 20, 30, 255)
    return img


def _size(png: bytes) -> tuple[int, int]:
    height, width = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_UNCHANGED).shape[:2]
    return width, height


@pytest.mark.parametrize(
    ('box', 'expected'),
    [((20, 15), (20, 15)), ((9, 15), (60, 50)), ((0, 0), (1, 1))],
    ids=['trimmed', 'too small to trim', 'fully transparent'],
)
def test_transparent_padding_is_trimmed(box, expected):
    assert _size(ImageDecoder._trim_transparent_pixels(_png(_padded(*box)))) == expected


def test_images_without_padding_stay_as_they_are():
    opaque = _png(np.zeros((20, 20, 3), np.uint8))
    full = _png(np.full((20, 20, 4), 255, np.uint8))
    for png in (opaque, full, b'no image'):
        assert ImageDecoder._trim_transparent_pixels(png) == png


@pytest.mark.parametrize(
    ('data', 'svg'),
    [(b'<svg width="1"/>', True), (b'  <?xml version="1.0"?><svg/>', True), (b'\x89PNG\r\n', False), (b'<sv', False)],
)
def test_svg_is_recognized(data, svg):
    assert ImageDecoder._is_svg(data) is svg
    if not svg:
        assert ImageDecoder.preprocess_icon(data) == data


def test_alpha_becomes_the_mask():
    screenshot = _png(np.zeros((80, 80, 3), np.uint8))
    _, icon, mask = ImageDecoder.decode_images_with_alpha(screenshot, _png(_padded(20, 15)))
    assert icon.shape == (50, 60, 3)
    assert np.count_nonzero(mask) == 20 * 15
    assert ImageDecoder.decode_images_with_alpha(screenshot, screenshot)[2] is None
    with pytest.raises(ImageDecodingError):
        ImageDecoder.decode_images_with_alpha(screenshot, b'no image')


def test_canny_writes_its_debug_images(tmp_path, monkeypatch):
    icon = np.full((40, 40, 3), 200, np.uint8)
    cv2.rectangle(icon, (8, 8), (31, 31), (30, 60, 200), 3)
    screenshot = np.full((200, 300, 3), 240, np.uint8)
    screenshot[50:90, 100:140] = icon
    monkeypatch.setattr(CannyEdgeMatcher, '_debug_output_dir', tmp_path / 'debug')
    assert CannyEdgeMatcher.find_icon_locations(_png(screenshot), _png(icon)).success
    names = {path.name.split('_2')[0] for path in (tmp_path / 'debug').iterdir()}
    assert names == {
        'canny_edges_screenshot',
        'canny_edges_icon',
        'canny_matches',
        'canny_comparison',
        'canny_best_scale',
    }


def test_canny_result_does_not_depend_on_writing_debug_images(tmp_path, monkeypatch):
    """A debug folder that cannot be written costs the images, not the match."""
    (tmp_path / 'file').write_text('')
    monkeypatch.setattr(CannyEdgeMatcher, '_debug_output_dir', tmp_path / 'file')
    icon = np.full((40, 40, 3), 200, np.uint8)
    cv2.rectangle(icon, (8, 8), (31, 31), (30, 60, 200), 3)
    screenshot = cv2.copyMakeBorder(icon, 50, 50, 50, 50, cv2.BORDER_CONSTANT, value=(200, 200, 200))
    assert CannyEdgeMatcher.find_icon_locations(_png(screenshot), _png(icon)).success
