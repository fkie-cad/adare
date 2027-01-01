"""Golden test for icon detection (find_icon).

Detection decides where the client clicks, so the result of every stage and of the whole
pipeline is pinned here on drawn screens: opaque, transparent and SVG icons, scaled and
repeated ones, on cluttered and on uniform screens. A failure means experiment clicks may
change. Do not re-record to get a refactoring through; when a change of the results is
intended, run ``python adare-cv-server/tests/test_find_icon_golden.py``.

On the platform the golden file was recorded on, everything must be equal. Elsewhere SIFT
and ORB find slightly different key points, so there the test compares the matches of the
template stages and allows small differences in similarity.
"""

import base64
import json
import platform
from pathlib import Path

import cv2
import numpy as np
import pytest
from adare_cv_server import server
from adare_cv_server.feature_matching import (
    CannyEdgeMatcher,
    MultiScaleTemplateMatcher,
    ORBMatcher,
    SIFTMatcher,
    TemplateMatcher,
)
from adare_cv_server.image_processing import ImageDecoder

GOLDEN = Path(__file__).parent / 'fixtures' / 'find_icon_golden.json'
PLATFORM = f'{platform.system()} {platform.machine()} cv2 {cv2.__version__}'
KEY_POINT_METHODS = {'orb', 'sift'}


def _png(img: np.ndarray) -> bytes:
    ok, buf = cv2.imencode('.png', img)
    assert ok
    return buf.tobytes()


def _screen() -> np.ndarray:
    """A 640x480 desktop with a panel, a window, text lines and buttons."""
    img = np.full((480, 640, 3), (120, 90, 60), np.uint8)
    cv2.rectangle(img, (0, 0), (639, 24), (45, 45, 45), -1)
    cv2.rectangle(img, (180, 60), (620, 440), (245, 245, 245), -1)
    cv2.rectangle(img, (180, 60), (620, 88), (210, 205, 200), -1)
    for row in range(9):
        cv2.putText(img, f'Document {row * 37} report.txt', (300, 130 + row * 34), 0, 0.5, (40, 40, 40), 1)
        cv2.rectangle(img, (560, 116 + row * 34), (605, 134 + row * 34), (180, 120 + row * 10, 60), 1 + row % 2)
    return img


def _textured() -> np.ndarray:
    icon = np.full((40, 40, 3), (200, 140, 60), np.uint8)
    icon[:] = (icon * np.linspace(0.6, 1.0, 40)[:, None, None]).astype(np.uint8)
    cv2.circle(icon, (20, 20), 14, (30, 60, 200), -1)
    cv2.circle(icon, (15, 15), 4, (250, 250, 250), -1)
    cv2.line(icon, (8, 34), (34, 8), (10, 10, 10), 2)
    cv2.putText(icon, 'Ag', (10, 32), 0, 0.6, (255, 255, 0), 1)
    return icon


def _flat() -> np.ndarray:
    icon = np.full((36, 36, 3), (60, 160, 60), np.uint8)
    icon[14:22, 6:30] = 255
    return icon


def _with_alpha(icon: np.ndarray, transparent_corners: bool) -> np.ndarray:
    alpha = np.full(icon.shape[:2], 255, np.uint8)
    if transparent_corners:
        alpha[:] = 0
        cv2.circle(alpha, (icon.shape[1] // 2, icon.shape[0] // 2), min(icon.shape[:2]) // 2 - 2, 255, -1)
    return np.dstack([icon, alpha])


def _paste(screen: np.ndarray, icon: np.ndarray, x: int, y: int, scale: float = 1.0) -> None:
    size = (round(icon.shape[1] * scale), round(icon.shape[0] * scale))
    icon = cv2.resize(icon, size, interpolation=cv2.INTER_LINEAR_EXACT)
    region = screen[y : y + size[1], x : x + size[0]]
    region[:] = np.where(icon[:, :, 3:] > 128, icon[:, :, :3], region) if icon.shape[2] == 4 else icon


SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">
<rect x="3" y="3" width="18" height="18" fill="#2266cc"/><rect x="6" y="6" width="12" height="5" fill="#ffffff"/>
<rect x="8" y="14" width="8" height="6" fill="#ffcc00"/></svg>"""


def _svg_pixels() -> np.ndarray | None:
    """The drawn SVG at twice its nominal size, or None without the cairo library."""
    try:
        import cairosvg  # noqa: F401 - raises OSError when the native library is missing
    except (ImportError, OSError):
        return None
    png = ImageDecoder.preprocess_icon(SVG)
    icon = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_UNCHANGED)
    return cv2.resize(icon, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_LINEAR_EXACT)


def _cases() -> dict[str, tuple[np.ndarray, bytes]]:
    """Case name -> (screen, encoded icon)."""
    textured, flat = _textured(), _flat()
    transparent = _with_alpha(textured, transparent_corners=True)
    uniform = np.full((300, 400, 3), 240, np.uint8)
    cases = {}

    def case(name: str, icon: np.ndarray, places: list[tuple], screen: np.ndarray, encoded: bytes | None = None):
        screen = screen.copy()
        for place in places:
            _paste(screen, icon, *place)
        cases[name] = (screen, encoded or _png(icon))

    case('opaque', textured, [(60, 200)], _screen())
    case('opaque repeated', textured, [(20, 60), (100, 200), (40, 380)], _screen())
    case('opaque scaled 1.5', textured, [(60, 200, 1.5)], _screen())
    case('opaque scaled 0.6', textured, [(60, 200, 0.6)], _screen())
    case('opaque between two scales', textured, [(60, 200, 1.2)], _screen())
    case('opaque absent', textured, [], _screen())
    case('opaque on uniform screen', textured, [(200, 100)], uniform)
    case('flat', flat, [(60, 200)], _screen())
    case('flat repeated', flat, [(30, 60), (120, 60), (30, 300)], _screen())
    case('opaque with alpha channel', _with_alpha(textured, transparent_corners=False), [(60, 200)], _screen())
    case('transparent', transparent, [(60, 200)], _screen())
    case('transparent repeated and scaled', transparent, [(20, 60), (90, 200, 2.0)], _screen())
    case('transparent on uniform screen', transparent, [(200, 100)], uniform)
    case('transparent absent', transparent, [], _screen())
    svg_pixels = _svg_pixels()
    if svg_pixels is not None:
        case('svg', svg_pixels, [(60, 200)], _screen(), SVG)
    case('icon larger than screen', textured, [], uniform[:30, :60])
    return cases


CASES = _cases()
ALL_CASES = sorted({*CASES, 'svg'})


def _detect(name: str) -> dict:
    """What each stage and the whole pipeline find, as JSON data."""
    screen, icon = CASES[name]
    shot = _png(screen)
    png = ImageDecoder.preprocess_icon(icon)
    _, _, mask = ImageDecoder.decode_images_with_alpha(shot, png)
    stages = {
        'canny_edge': CannyEdgeMatcher.find_icon_locations(shot, png),
        'multiscale_template': MultiScaleTemplateMatcher.find_icon_locations(shot, png, icon_mask=mask),
        'orb': ORBMatcher.find_icon_locations(shot, png),
        'sift': SIFTMatcher.find_icon_locations(shot, png),
    }
    if name != 'icon larger than screen':  # matchTemplate raises, which the pipeline handles
        stages['template'] = TemplateMatcher.find_icon_locations(shot, png, icon_mask=mask)
    result = server._find_icon_sync(base64.b64encode(icon).decode(), base64.b64encode(shot).decode(), 7, 3)
    result.pop('equal_to_best', None)  # test_copies.py
    result['contributing_methods'] = [sorted(methods) for methods in result['contributing_methods']]
    found = {
        'result': result,
        'stages': {
            stage: [list(match) for match in zip(r.locations, r.similarities, r.scales, r.sizes, strict=True)]
            for stage, r in stages.items()
        },
    }
    return json.loads(json.dumps(found, default=float))


def _first_copy(found: dict, place: list, similarity: float) -> list:
    """The template stage returns one match; of equal copies of an icon, the processor's rounding picks it."""
    copies = [p for p, sim, *_ in found['stages']['multiscale_template'] if abs(sim - similarity) < 1e-3]
    return min(copies) if place in copies else place


def _template_matches(found: dict) -> list[tuple]:
    """Matches of the template stages, without those that ORB or SIFT take part in."""
    result = found['result']
    matches = [
        ('result', *place, *size, method, similarity)
        for place, size, method, similarity in zip(
            result['locations'], result.get('sizes', []), result['methods'], result['similarities'], strict=True
        )
        if method not in KEY_POINT_METHODS
    ]
    for stage, stage_matches in found['stages'].items():
        if stage not in KEY_POINT_METHODS:
            matches += [
                (stage, *(_first_copy(found, place, sim) if stage == 'template' else place), *size, str(scale), sim)
                for place, sim, scale, size in stage_matches
            ]
    return sorted(matches)


@pytest.mark.parametrize('name', ALL_CASES)
@pytest.mark.parametrize('parallel_stages', ['1', '0'], ids=['parallel', 'sequential'])
def test_detection_is_unchanged(monkeypatch, name, parallel_stages):
    monkeypatch.setenv('ADARE_CV_PARALLEL_STAGES', parallel_stages)
    if name not in CASES:
        pytest.skip('SVG icons need the cairo library')
    golden = json.loads(GOLDEN.read_text(encoding='utf-8'))
    found, expected = _detect(name), golden['cases'][name]
    if golden['recorded_on'] == PLATFORM:
        assert found == expected
        return
    found, expected = _template_matches(found), _template_matches(expected)
    assert [m[:-1] for m in found] == [m[:-1] for m in expected]
    assert [m[-1] for m in found] == pytest.approx([m[-1] for m in expected], abs=1e-3)


def test_golden_covers_every_case_and_stage():
    """The pinned results are real detections, not a list of empty ones."""
    golden = json.loads(GOLDEN.read_text(encoding='utf-8'))['cases']
    assert sorted(golden) == ALL_CASES
    for stage in ('canny_edge', 'multiscale_template', 'orb', 'sift', 'template'):
        assert any(case['stages'].get(stage) for case in golden.values()), stage
    x, y = golden['opaque']['result']['locations'][0]
    assert (x - 7, y - 3) == (80, 220)


if __name__ == '__main__':
    assert sorted(CASES) == ALL_CASES, 'recording needs the cairo library'
    recorded = {'recorded_on': PLATFORM, 'cases': {name: _detect(name) for name in CASES}}
    GOLDEN.write_text(json.dumps(recorded, indent=1) + '\n', encoding='utf-8')
