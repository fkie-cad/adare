"""What the multi-scale matchers share: search the scales on a few threads, pick the best matches."""

import logging
import os
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from functools import cache
from itertools import islice
from threading import BoundedSemaphore
from typing import Any

import numpy as np

from .constants import CVConstants
from .image_processing import FeatureMatchingResult, non_maximum_suppression

log = logging.getLogger(__name__)


def scale_threads() -> int:
    """Threads per scale search: ``ADARE_CV_THREADS``, default 4, never more than the CPUs."""
    configured = int(os.environ.get('ADARE_CV_THREADS') or CVConstants.SCALE_SEARCH_THREADS)
    return max(1, min(configured, os.cpu_count() or 1))


def max_threads() -> int:
    """How many threads may be busy with matching at once, over all searches of this process.

    ``ADARE_CV_MAX_THREADS``, default: half the CPUs up to 8, but at least one scale
    search (:func:`scale_threads`). Every run on a host has a server of its own.
    """
    cpus = os.cpu_count() or 1
    configured = int(os.environ.get('ADARE_CV_MAX_THREADS') or 0)
    return max(1, configured or max(scale_threads(), min(CVConstants.MAX_THREADS, cpus // 2)))


@cache
def cpu_slots() -> BoundedSemaphore:
    """Held by a thread while it does the CPU work of one scale or one single-threaded stage."""
    return BoundedSemaphore(max_threads())


def map_in_order(fn: Callable[[Any], Any], items: Iterable[Any], threads: int | None = None) -> Iterator[Any]:
    """Like ``map(fn, items)``, but computes up to *threads* items ahead in parallel.

    ``cv2.matchTemplate`` releases the GIL, so the scales of one search run in parallel.
    Results come in the order of *items*, and an exception is raised at the item that
    caused it, so a caller that stops early (exact match found) sees exactly what a
    sequential loop would have seen. Only a small window is computed ahead: a result
    matrix is as large as the screenshot, and work past an early stop is wasted.
    """
    threads = threads or scale_threads()
    if threads == 1:
        yield from map(fn, items)
        return

    remaining = iter(items)
    window: deque[Future] = deque()
    with ThreadPoolExecutor(threads, thread_name_prefix='scale-search') as pool:
        try:
            window.extend(pool.submit(fn, item) for item in islice(remaining, threads))
            while window:
                result = window.popleft().result()
                window.extend(pool.submit(fn, item) for item in islice(remaining, 1))
                yield result
        finally:
            for future in window:
                future.cancel()


@dataclass(frozen=True)
class ScalePeaks:
    """Where one scale of an icon matches: top-left corners (y, x) with their similarities."""

    scale: float
    size: tuple[int, int]  # (width, height) of the icon at this scale
    corners: tuple[np.ndarray, ...]
    similarities: np.ndarray
    best: float  # best similarity on the whole screenshot, also when below the threshold

    @classmethod
    def of(cls, result: np.ndarray, threshold: float, scale: float, size: tuple[int, int]) -> 'ScalePeaks':
        """The positions of a ``cv2.matchTemplate`` *result* that reach *threshold*."""
        corners = np.where(result >= threshold)
        return cls(scale, size, corners, result[corners], np.max(result) if result.size > 0 else -1)


@dataclass(frozen=True)
class ScaleMatch:
    """One match, with its center in screenshot coordinates."""

    location: tuple[int, int]
    similarity: float
    scale: float
    size: tuple[int, int]


def scaled_size(
    icon_shape: tuple[int, ...], scale: float, screenshot_shape: tuple[int, ...], min_size: int
) -> tuple[int, int] | None:
    """(width, height) of the icon at *scale*, or None if it is too small or larger than the screenshot."""
    width, height = int(icon_shape[1] * scale), int(icon_shape[0] * scale)
    if width < min_size or height < min_size:
        log.info(f"Skipping scale {scale:.2f}x - icon would be {width}x{height} (below minimum {min_size}x{min_size})")
        return None
    if height > screenshot_shape[0] or width > screenshot_shape[1]:
        log.info(
            f"Skipping scale {scale:.2f}x - icon would be {width}x{height}, "
            f"screenshot is {screenshot_shape[1]}x{screenshot_shape[0]}"
        )
        return None
    return width, height


def search_scales(
    match_scale: Callable[[float], ScalePeaks | None], scales: Iterable[float], label: str
) -> tuple[list[ScaleMatch], float | None]:
    """All matches of *match_scale* over *scales*, and the scale of an exact match (> 0.95), which ends the search."""
    matches: list[ScaleMatch] = []

    def match_in_slot(scale: float) -> ScalePeaks | None:
        with cpu_slots():
            return match_scale(scale)

    for peaks in map_in_order(match_in_slot, scales):
        if peaks is None:
            continue
        width, height = peaks.size
        for y, x, similarity in zip(*peaks.corners, peaks.similarities, strict=True):
            if not np.isfinite(similarity):
                continue
            center = (int(x + width // 2), int(y + height // 2))
            matches.append(ScaleMatch(center, float(similarity), peaks.scale, peaks.size))
            log.info(
                f"{label} match at scale {peaks.scale:.2f}x ({width}x{height} pix.): "
                f"similarity {similarity:.3f} at {center}"
            )
        if peaks.best > 0.95:
            log.info(f"Early termination at scale {peaks.scale:.2f}x - found exact match ({peaks.best:.3f})")
            return matches, peaks.scale
    return matches, None


def best_matches(
    matches: list[ScaleMatch], method: str, label: str, threshold: float, fallback_threshold: float
) -> FeatureMatchingResult:
    """The matches of a scale search without overlapping duplicates, best first."""
    if not matches:
        log.info(f"{label} - no matches above fallback threshold {fallback_threshold}")
        return FeatureMatchingResult([], [], method)

    locations, similarities = non_maximum_suppression(
        [m.location for m in matches],
        [m.similarity for m in matches],
        [m.size for m in matches],
        overlap_threshold=CVConstants.NMS_OVERLAP_THRESHOLD,
    )
    # Several scales can match at one location: the last one gives scale and size
    by_location = {m.location: m for m in matches}
    ranked = sorted(zip(locations, similarities, strict=True), key=lambda match: match[1], reverse=True)

    best = ranked[0][1]
    level = f"threshold {threshold}" if best >= threshold else f"fallback {fallback_threshold}"
    log.info(f"{label} found {len(ranked)} matches (best: {best:.3f} >= {level})")
    return FeatureMatchingResult(
        [location for location, _ in ranked],
        [similarity for _, similarity in ranked],
        method,
        scales=[by_location[location].scale for location, _ in ranked],
        sizes=[by_location[location].size for location, _ in ranked],
    )
