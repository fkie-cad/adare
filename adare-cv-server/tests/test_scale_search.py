"""The scales of one icon search run in parallel, with the results of a sequential loop."""

import threading
import time

import cv2
import numpy as np
import pytest
from adare_cv_server.feature_matching import CannyEdgeMatcher, MultiScaleTemplateMatcher
from adare_cv_server.scale_search import map_in_order, scale_threads


@pytest.mark.parametrize('threads', [1, 2, 4])
def test_results_come_in_input_order(threads):
    def slow_first(n):
        time.sleep(0.02 if n == 0 else 0)
        return n * n

    assert list(map_in_order(slow_first, range(10), threads)) == [n * n for n in range(10)]


def test_items_run_in_parallel():
    barrier = threading.Barrier(3, timeout=5)  # breaks unless three items run at once
    assert len(list(map_in_order(lambda _: barrier.wait(), range(3), 3))) == 3


def test_stopping_early_does_not_start_the_remaining_items():
    started = []
    for result in map_in_order(lambda n: started.append(n) or n, range(100), 4):
        if result == 2:
            break
    assert len(started) <= 2 + 1 + 4


@pytest.mark.parametrize('threads', [1, 4])
def test_an_error_is_raised_at_its_item(threads):
    results = map_in_order(lambda n: 1 // (2 - n), range(5), threads)
    assert [next(results), next(results)] == [0, 1]
    with pytest.raises(ZeroDivisionError):
        next(results)


@pytest.mark.parametrize(('value', 'expected'), [('1', 1), ('0', 1), ('', 4)])
def test_threads_come_from_the_environment(monkeypatch, value, expected):
    monkeypatch.setattr('os.cpu_count', lambda: 16)
    monkeypatch.setenv('ADARE_CV_THREADS', value)
    assert scale_threads() == expected


@pytest.mark.parametrize('scale', [1.0, 1.5, 1.2])  # 1.2 is no tested scale: no exact match, no early stop
@pytest.mark.parametrize('masked', [False, True])
def test_matchers_find_the_same_with_one_and_four_threads(monkeypatch, scale, masked):
    icon = np.full((40, 40, 3), 200, np.uint8)
    cv2.circle(icon, (20, 20), 14, (30, 60, 200), 3)
    cv2.line(icon, (8, 30), (30, 8), (10, 10, 10), 3)
    screenshot = np.full((300, 400, 3), 240, np.uint8)  # uniform: gives inf/nan with a mask
    size = int(40 * scale)
    screenshot[100 : 100 + size, 150 : 150 + size] = cv2.resize(icon, (size, size))
    mask = np.zeros((40, 40), np.uint8)
    cv2.circle(mask, (20, 20), 18, 255, -1)
    shot_png, icon_png = (cv2.imencode('.png', i)[1].tobytes() for i in (screenshot, icon))

    found = []
    for threads in ('1', '4'):
        monkeypatch.setenv('ADARE_CV_THREADS', threads)
        canny = CannyEdgeMatcher.find_icon_locations(shot_png, icon_png)
        template = MultiScaleTemplateMatcher.find_icon_locations(shot_png, icon_png, icon_mask=mask if masked else None)
        found.append([(r.locations, r.similarities, r.scales, r.sizes) for r in (canny, template)])
    assert found[0] == found[1]
    if scale != 1.2:
        assert found[0][1][0], 'the template matcher should find the icon'
