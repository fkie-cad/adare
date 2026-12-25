"""The stages of find_icon run at the same time, with the results of running them one after another."""

import base64
import threading
import time

import cv2
import numpy as np
import pytest
from adare_cv_server import scale_search, server
from adare_cv_server.exceptions import FeatureMatchingError
from adare_cv_server.image_processing import (
    DetectionMatch,
    FeatureMatchingResult,
    _calculate_iou,
    non_maximum_suppression,
)

STAGES = ['CannyEdgeMatcher', 'MultiScaleTemplateMatcher', 'ORBMatcher', 'SIFTMatcher', 'TemplateMatcher']
METHODS = ['canny_edge', 'multiscale_template', 'orb', 'sift', 'template']


@pytest.fixture(params=['1', '0'], ids=['parallel', 'sequential'])
def parallel(request, monkeypatch):
    monkeypatch.setenv('ADARE_CV_PARALLEL_STAGES', request.param)
    return request.param == '1'


@pytest.fixture
def stages(monkeypatch):
    """Replace every stage; ``stages[name] = fn`` sets what one does (default: finds nothing)."""
    behavior = {}
    for name, method in zip(STAGES, METHODS, strict=True):

        def find(*_args, _name=name, _method=method, **_kwargs):
            return behavior.get(_name, lambda: FeatureMatchingResult([], [], _method))()

        monkeypatch.setattr(getattr(server, name), 'find_icon_locations', staticmethod(find))
    monkeypatch.setattr(server, '_is_textured', lambda *_: True)
    return behavior


def _find_icon(**options):
    img = base64.b64encode(cv2.imencode('.png', np.zeros((20, 20, 3), np.uint8))[1].tobytes()).decode()
    return server._find_icon_sync(img, img, **options)


def _found(method, location=(50, 50), similarity=1.0, **more):
    return lambda: FeatureMatchingResult([location], [similarity], method, **more)


def test_stages_run_at_the_same_time_or_one_after_another(stages, parallel):
    running, most = [], []
    lock = threading.Lock()

    def slow():
        with lock:
            running.append(1)
            most.append(len(running))
        time.sleep(0.05)
        with lock:
            running.pop()
        return FeatureMatchingResult([], [], 'template')

    stages.update(dict.fromkeys(STAGES, slow))
    _find_icon()
    assert len(most) == 5
    assert (max(most) > 1) is parallel


def test_ties_do_not_depend_on_which_stage_finishes_first(stages, parallel):
    """Overlapping matches with equal weighted similarity: which one survives depends on their order."""

    def slow_canny():
        time.sleep(0.05)
        return _found('canny_edge', (50, 50), similarity=0.8)()

    stages['CannyEdgeMatcher'] = slow_canny
    stages['TemplateMatcher'] = _found('template', (52, 50), similarity=1.0)
    result = _find_icon()
    assert (result['methods'], result['locations']) == (['template'], [(52, 50)])


@pytest.mark.parametrize('error', [FeatureMatchingError('x'), ValueError('x'), cv2.error('x'), KeyError('x')])
def test_a_failing_stage_does_not_lose_the_others(stages, parallel, error):
    def fail():
        raise error

    stages['CannyEdgeMatcher'] = fail
    stages['SIFTMatcher'] = _found('sift', similarity=20)
    result = _find_icon(offset_x=5, offset_y=6)
    assert result['locations'] == [(55, 56)]
    assert result['methods'] == ['sift']
    assert result['sizes'] == [[20, 20]]  # estimated from the icon, as the stage reports none


def test_orb_and_sift_can_be_left_out(stages, parallel):
    stages['ORBMatcher'] = _found('orb')
    stages['SIFTMatcher'] = _found('sift')
    assert _find_icon()['locations']
    assert _find_icon(use_orb=False, use_sift=False)['method_used'] == 'no_matches'


def test_contributing_methods_have_a_fixed_order(stages, parallel):
    for name, method in zip(STAGES, METHODS, strict=True):
        stages[name] = _found(method)
    assert _find_icon()['contributing_methods'] == [METHODS]


# ---------------------------------------------------------------------------
# Limit of busy threads
# ---------------------------------------------------------------------------


def test_the_limit_holds_across_searches(monkeypatch):
    monkeypatch.setattr(scale_search, 'max_threads', lambda: 2)
    scale_search.cpu_slots.cache_clear()
    busy, most = [], []
    lock = threading.Lock()

    def work(_scale):
        with lock:
            busy.append(1)
            most.append(len(busy))
        time.sleep(0.005)
        with lock:
            busy.pop()

    try:
        searches = [
            threading.Thread(target=scale_search.search_scales, args=(work, range(10), 'test')) for _ in range(3)
        ]
        for search in searches:
            search.start()
        for search in searches:
            search.join(10)
    finally:
        scale_search.cpu_slots.cache_clear()
    assert len(most) == 30
    assert max(most) == 2


@pytest.mark.parametrize(
    ('cpus', 'configured', 'scale_threads', 'expected'),
    [
        (16, '', '', 8),
        (64, '', '', 8),
        (8, '', '', 4),
        (4, '', '', 4),
        (2, '', '', 2),
        (16, '3', '', 3),
        (16, '', '12', 12),
    ],
)
def test_limit_by_host_size_and_environment(monkeypatch, cpus, configured, scale_threads, expected):
    monkeypatch.setattr('os.cpu_count', lambda: cpus)
    monkeypatch.setenv('ADARE_CV_MAX_THREADS', configured)
    monkeypatch.setenv('ADARE_CV_THREADS', scale_threads)
    assert scale_search.max_threads() == expected


# ---------------------------------------------------------------------------
# Aggregation and non-maximum suppression
# ---------------------------------------------------------------------------


def _match(location, weighted, method='template', size=(20, 20), scale=1.0):
    return DetectionMatch(location, weighted, method, scale, size, weighted)


def test_aggregation_keeps_the_best_of_overlapping_matches():
    matches = [_match((50, 50), 0.8), _match((52, 51), 0.9, 'orb'), _match((200, 50), 0.5, 'sift')]
    result = server._aggregate_matches(matches, 10, (20, 20))
    assert result['locations'] == [(52, 51), (200, 50)]
    assert result['similarities'] == [0.9, 0.5]
    assert result['methods'] == ['orb', 'sift']
    assert result['method_used'] == 'aggregated'


def test_aggregation_names_every_method_at_one_place():
    matches = [_match((50, 50), 0.9, 'orb'), _match((50, 50), 0.8, 'canny_edge', size=(24, 24))]
    result = server._aggregate_matches(matches, 10, (20, 20))
    assert result['contributing_methods'] == [['canny_edge', 'orb']]
    assert result['sizes'] == [[20, 20]]
    assert result['method_used'] == 'orb'


def test_aggregation_limits_the_results_and_estimates_missing_sizes():
    matches = [_match((100 * i, 50), 0.1 * i, size=(0, 0), scale=2.0) for i in range(1, 6)]
    result = server._aggregate_matches(matches, 2, (20, 10))
    assert result['locations'] == [(500, 50), (400, 50)]
    assert result['sizes'] == [[40, 20], [40, 20]]
    assert server._aggregate_matches([], 2, (20, 10))['method_used'] == 'no_matches'


def test_aggregation_reports_a_click_point_once_with_the_box_of_its_best_match():
    """A small and a large box around one center both pass the NMS (their IoU is low)."""
    small, large = _match((50, 50), 0.8, 'canny_edge', size=(10, 10)), _match((50, 50), 0.9, 'orb', size=(40, 40))
    for matches in ([small, large], [large, small]):
        result = server._aggregate_matches([*matches, _match((200, 50), 0.5)], 10, (20, 20))
        assert result['locations'] == [(50, 50), (200, 50)]
        assert result['sizes'] == [[40, 40], [20, 20]]
        assert result['methods'] == ['orb', 'template']
        assert result['contributing_methods'] == [['canny_edge', 'orb'], ['template']]


def test_aggregation_gives_the_box_of_the_match_that_was_kept_among_equals():
    matches = [_match((50, 50), 0.9, 'canny_edge', size=(20, 20)), _match((50, 50), 0.9, 'template', size=(22, 22))]
    result = server._aggregate_matches(matches, 10, (20, 20))
    assert (result['methods'], result['sizes']) == (['template'], [[22, 22]])


@pytest.mark.parametrize(
    ('center', 'size', 'expected'),
    [((50, 50), (20, 20), 1.0), ((60, 50), (20, 20), 1 / 3), ((70, 50), (20, 20), 0.0), ((90, 90), (20, 20), 0.0)],
)
def test_iou(center, size, expected):
    box = np.array((50, 50)), np.array((20, 20))
    assert _calculate_iou(*box, np.array(center), np.array(size)) == pytest.approx(expected)


def test_suppression_keeps_input_order_and_the_last_of_equals():
    kept = non_maximum_suppression([(0, 0), (100, 0), (1, 0)], [0.9, 0.95, 0.9], [(20, 20)] * 3)
    assert kept == [1, 2]
    assert non_maximum_suppression([], [], []) == []
