"""The icon search that checks every hit at full resolution (the default)."""

import asyncio
import base64

import cv2
import numpy as np
import pytest
from adare_cv_server import server, verified_search
from adare_cv_server.constants import VerifiedSearchConstants as Settings
from adare_cv_server.verified_search import Screen, SearchedScreen, Template, similarity_map
from icon_test_set import PLACES, TRANSPARENT, desktop, folder, png, show, symbol


def _find(screen: np.ndarray, icon: np.ndarray) -> dict:
    return verified_search.find_icon(png(screen), png(icon))


def _finds(found: dict, center: tuple[int, int], tolerance: int = 2) -> bool:
    return bool(found['locations']) and np.abs(np.subtract(found['locations'][0], center)).max() <= tolerance


@pytest.mark.parametrize('scale', [0.5, 0.8, 1.0, 1.2, 1.25, 1.5, 2.0])
@pytest.mark.parametrize('place', PLACES)
@pytest.mark.parametrize('name', TRANSPARENT)
def test_a_transparent_icon_is_found_in_any_size(name, place, scale):
    screen = desktop()
    center = show(screen, TRANSPARENT[name], PLACES[place], scale)
    found = _find(screen, TRANSPARENT[name])
    assert _finds(found, center)
    assert found['sizes'][0] == pytest.approx([48 * scale] * 2, abs=2)


@pytest.mark.parametrize('scale', [0.8, 1.0, 1.25, 1.5])
@pytest.mark.parametrize('place', PLACES)
def test_a_crop_of_another_screenshot_is_found(place, scale):
    icon, small = folder('plus'), desktop()
    x, y = PLACES[place]
    show(small, icon, (x, y))
    crop = small[y : y + 48, x : x + 48]
    screen = desktop(seed=4)
    size = round(48 * scale)
    screen[300 : 300 + size, 700 : 700 + size] = cv2.resize(crop, (size, size), interpolation=cv2.INTER_AREA)
    assert _finds(_find(screen, crop), (700 + size // 2, 300 + size // 2))


@pytest.mark.parametrize('scale', [0.5, 1.0, 1.25, 2.0])
@pytest.mark.parametrize(('shown', 'searched'), [(235, 235), (235, 20)], ids=['same color', 'other theme'])
def test_a_symbol_of_one_color_is_found_by_its_shape(shown, searched, scale):
    screen = desktop()
    center = show(screen, symbol(shown), PLACES['panel'], min(scale, 1.1))
    assert _finds(_find(screen, symbol(searched)), center)


@pytest.mark.parametrize('seed', range(4))
def test_nothing_is_found_where_the_icon_is_not(seed):
    for icon in (*TRANSPARENT.values(), symbol(20), symbol(235)):
        found = _find(desktop(seed), icon)
        assert (found['locations'], found['method_used']) == ([], 'no_matches')


@pytest.mark.parametrize('opaque', [False, True])
def test_an_icon_with_another_badge_is_not_the_icon(opaque):
    """ "New Case" and "Open Case" differ in the sign on a small badge only."""
    screen = np.full((300, 400, 3), 240, np.uint8)
    center = show(screen, folder('arrow'), (100, 100))
    icon = folder('plus')
    if opaque:
        crop = np.full((48, 48, 3), 240, np.uint8)
        show(crop, icon, (0, 0))
        icon = crop
    found = _find(screen, icon)
    assert not found['locations']
    assert found['near_miss']['location'] == center
    assert found['near_miss']['similarity'] < Settings.THRESHOLD

    right = show(screen, folder('plus'), (250, 100))
    assert _find(screen, icon)['locations'] == [right]


def test_a_focus_frame_around_the_icon_does_not_matter():
    """With the frame, the icon with the wrong badge used to be more similar than the right one."""
    crop = np.full((48, 48, 3), 240, np.uint8)
    show(crop, folder('plus'), (0, 0))
    screen = np.full((300, 400, 3), 240, np.uint8)
    focused = show(screen, folder('plus'), (100, 100))
    screen[100, 96:152:2] = screen[147, 96:152:2] = 0
    show(screen, folder('arrow'), (250, 100))
    assert _find(screen, crop)['locations'] == [focused]


def test_a_dimmed_icon_is_found():
    screen = desktop()
    center = show(screen, TRANSPARENT['badge'], PLACES['wallpaper'])
    assert _finds(_find((screen * 0.3).astype(np.uint8), TRANSPARENT['badge']), center)


@pytest.mark.parametrize('scale', [1.0, 1.5])
def test_every_copy_of_the_icon_is_found(scale):
    screen = desktop()
    centers = {
        show(screen, TRANSPARENT['document'], (460 + 80 * i, 100 + 90 * j), scale) for i in range(6) for j in range(4)
    }
    found = _find(screen, TRANSPARENT['document'])
    assert len(found['locations']) == 24
    assert {min(centers, key=lambda c: np.hypot(*np.subtract(c, spot))) for spot in found['locations']} == centers


@pytest.mark.parametrize('channels', [1, 3, 4])
def test_an_icon_without_structure_is_found_nowhere(channels):
    plain = np.full((20, 20, channels), 255, np.uint8)
    assert _find(np.full((60, 80, 3), 255, np.uint8), plain) == {
        'locations': [],
        'similarities': [],
        'methods': [],
        'contributing_methods': [],
        'sizes': [],
        'method_used': 'no_matches',
    }


def test_an_icon_larger_than_the_screen_is_not_found():
    assert not _find(desktop()[:40, :40], cv2.resize(TRANSPARENT['disc'], (200, 200)))['locations']


@pytest.mark.parametrize('bits', [8, 16])
def test_icons_may_be_gray_or_have_16_bits(bits):
    screen = desktop()
    crop = cv2.cvtColor(screen[100:140, 600:680], cv2.COLOR_BGR2GRAY)
    icon = crop if bits == 8 else crop.astype(np.uint16) * 257
    assert _finds(_find(screen, icon), (640, 120))


@pytest.mark.parametrize('masked', [False, True])
def test_the_similarity_is_that_of_opencv(masked):
    screen = cv2.cvtColor(desktop(), cv2.COLOR_BGR2GRAY)
    icon = screen[100:132, 600:650].copy()
    mask = (np.indices(icon.shape).sum(axis=0) % 7 > 1).astype(np.float32) if masked else None
    expected = cv2.matchTemplate(screen.astype(np.float32), icon.astype(np.float32), cv2.TM_CCOEFF_NORMED, mask=mask)
    template = Template(icon.astype(np.float32), mask)
    for kind in (Screen, SearchedScreen):  # the second one computes with shared Fourier transforms
        scores = similarity_map(kind(screen), template)
        assert scores.shape == expected.shape
        compared = scores != 0  # plain areas are 0
        np.testing.assert_allclose(scores[compared], expected[compared], atol=2e-3)
        assert scores[100, 600] == pytest.approx(1, abs=1e-3)


def test_the_number_of_threads_does_not_change_the_result(monkeypatch):
    """A laptop with two cores must click where a server clicks."""
    screen = desktop()
    show(screen, TRANSPARENT['badge'], PLACES['window'], 1.25)
    show(screen, TRANSPARENT['badge'], PLACES['wallpaper'], 0.8)
    results = []
    for threads in ('1', '2', '8'):
        monkeypatch.setenv('ADARE_CV_THREADS', threads)
        results.append([_find(screen, icon) for icon in (TRANSPARENT['badge'], TRANSPARENT['disc'])])
    assert results[0] == results[1] == results[2]


@pytest.fixture
def search(monkeypatch):
    """The find_icon tool on a screen with the folder, or without it."""

    def run(selected: str, shown: bool = True, **options) -> dict:
        monkeypatch.setenv('ADARE_ICON_SEARCH', selected)
        screen = desktop()
        if shown:
            show(screen, folder('plus'), PLACES['window'], options.pop('scale', 1.0))
        images = [base64.b64encode(png(image)).decode() for image in (options.pop('icon', folder('plus')), screen)]
        find = getattr(server.find_icon, 'fn', server.find_icon)
        return asyncio.run(find(*images, **options))

    return run


def test_the_environment_selects_the_search(search):
    """Same screenshot and icon: the cache must not answer with the result of the other search."""
    assert search('verified')['method_used'] == 'verified'
    assert search('')['method_used'] == 'verified'
    assert search('stages')['method_used'] != 'verified'
    with pytest.raises(ValueError, match='ADARE_ICON_SEARCH'):
        search('verfied')


def test_the_offset_applies_to_matches_and_near_misses(search):
    x, y = PLACES['window'][0] + 24, PLACES['window'][1] + 24
    assert search('verified', offset_x=100, offset_y=7)['locations'] == [(x + 100, y + 7)]
    near_miss = search('verified', offset_x=100, offset_y=7, icon=folder('arrow'))['near_miss']
    assert near_miss['location'] == (x + 100, y + 7)


def test_a_low_threshold_of_the_client_does_not_let_lookalikes_through(search):
    """The client passes 0.7, which was chosen for the scores of the stages."""
    assert search('verified', icon=folder('arrow'), threshold=0.7)['locations'] == []


def test_an_unreadable_icon_is_an_error(search, monkeypatch):
    monkeypatch.setenv('ADARE_ICON_SEARCH', 'verified')
    broken = base64.b64encode(b'no image').decode()
    find = getattr(server.find_icon, 'fn', server.find_icon)
    assert 'error' in asyncio.run(find(broken, broken))


def test_an_exact_copy_beats_one_with_another_border():
    screen = np.full((300, 500, 3), 240, np.uint8)
    show(screen, folder(), (60, 100))
    show(screen, folder(), (300, 100))
    cv2.rectangle(screen, (296, 96), (351, 151), (200, 180, 160), 1)  # focus frame, inside the crop below
    crop = screen[96:152, 56:112].copy()
    found = _find(screen, crop)
    assert found['locations'] == [(84, 124), (324, 124)]
    assert found['similarities'][0] > found['similarities'][1] >= Settings.THRESHOLD
