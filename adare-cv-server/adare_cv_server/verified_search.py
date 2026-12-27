"""Icon search that picks its comparison by the icon and checks every hit at full resolution.

1. The original size is tried first. Most icons are crops of a screenshot, so this usually ends the search.
2. Otherwise evenly spaced sizes are compared on a reduced screenshot, which only suggests places.
3. The best places are compared again in color at full resolution, with the size fine-tuned.
4. A changed border (focus frame, hover) is forgiven, a different detail (another badge) is not.

One kind of score decides in the end, so hits can be ranked and one threshold separates found from absent.
"""

import logging
from dataclasses import dataclass, replace
from enum import Enum
from functools import cached_property
from threading import Lock
from typing import Any

import cv2
import numpy as np

from .constants import VerifiedSearchConstants as Settings
from .image_processing import ImageDecoder
from .scale_search import cpu_slots, map_in_order

log = logging.getLogger(__name__)

METHOD = 'verified'


class Comparison(Enum):
    """What of an icon is compared with the screen."""

    PICTURE = 'picture'  # no transparent pixel: all of it
    OPAQUE = 'opaque pixels'  # the screen shines through the others
    SHAPE = 'shape'  # one color only: its outline, in whatever color the theme shows it


@dataclass(frozen=True)
class Template:
    """An icon at one size, ready to compare."""

    pixels: np.ndarray  # float32, gray or BGR
    mask: np.ndarray | None = None  # float32 0/1, None: all pixels count
    inverted_too: bool = False  # darker than its surroundings is as good as lighter

    @property
    def size(self) -> tuple[int, int]:
        return self.pixels.shape[1], self.pixels.shape[0]


@dataclass(frozen=True)
class Hit:
    """A place where the icon may be: top-left corner in full resolution."""

    score: float
    scale: float
    x: int
    y: int
    size: tuple[int, int]

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.size[0] // 2, self.y + self.size[1] // 2


class Screen:
    """A screenshot (or a part of it) with what every comparison needs of it."""

    def __init__(self, pixels: np.ndarray):
        # 128 is subtracted because float32 has too few digits for sums of squares up to 255**2
        self.pixels = pixels.astype(np.float32) - 128

    @cached_property
    def channels(self) -> list[tuple[np.ndarray, np.ndarray]]:
        """Values and squared values of each color channel."""
        return [(channel, channel * channel) for channel in cv2.split(self.pixels)]

    def correlations(self, kernels: list[tuple[np.ndarray, list[np.ndarray]]]) -> list[np.ndarray]:
        """``cv2.matchTemplate(layer, kernel, TM_CCORR)`` for each kernel with each of its layers."""
        return [cv2.matchTemplate(layer, kernel, cv2.TM_CCORR) for kernel, layers in kernels for layer in layers]


class SearchedScreen(Screen):
    """A gray screenshot that is compared with many sizes: its Fourier transforms are computed once.

    That halves the time of a comparison. Read by several threads.
    """

    def __init__(self, pixels: np.ndarray):
        super().__init__(pixels)
        self._padded = tuple(cv2.getOptimalDFTSize(side) for side in self.pixels.shape)
        self._spectra = {id(layer): self._spectrum(layer) for layer in self.channels[0]}

    def _spectrum(self, layer: np.ndarray) -> np.ndarray:
        padded = np.zeros(self._padded, np.float32)
        padded[: layer.shape[0], : layer.shape[1]] = layer
        return cv2.dft(padded, nonzeroRows=layer.shape[0])

    def correlations(self, kernels: list[tuple[np.ndarray, list[np.ndarray]]]) -> list[np.ndarray]:
        found = []
        for kernel, layers in kernels:
            spectrum = self._spectrum(kernel)
            rows, columns = (self.pixels.shape[axis] - kernel.shape[axis] + 1 for axis in (0, 1))
            for layer in layers:
                product = cv2.mulSpectrums(self._spectra[id(layer)], spectrum, 0, conjB=True)
                result = cv2.dft(product, flags=cv2.DFT_INVERSE | cv2.DFT_SCALE, nonzeroRows=rows)
                found.append(result[:rows, :columns])
        return found


class Icon:
    """The icon to search, and how to compare it."""

    def __init__(self, bgr: np.ndarray, alpha: np.ndarray | None):
        self.bgr = bgr
        self.alpha = alpha
        self.shape = bgr.shape[:2]
        self.comparison = Comparison.PICTURE
        if alpha is not None and alpha.min() < 255:
            mask = ImageDecoder._opaque_pixels(alpha) > 0
            colors = bgr[mask]
            uniform = not len(colors) or colors.std(axis=0).max() < Settings.ONE_COLOR_STD_DEV
            self.comparison = Comparison.SHAPE if uniform else Comparison.OPAQUE

    @property
    def searchable(self) -> bool:
        """False for an icon without any structure, which would match every plain area."""
        shown = self.alpha if self.comparison is Comparison.SHAPE else self.bgr
        return float(shown.std(axis=(0, 1)).max()) >= 1

    def template(self, size: tuple[int, int], color: bool) -> Template:
        """The icon at *size*. Colors stored in transparent pixels do not mix into the visible ones."""
        shrinks = size[0] < self.shape[1]
        interpolation = cv2.INTER_AREA if shrinks else cv2.INTER_LINEAR
        if self.comparison is Comparison.SHAPE:
            return Template(
                cv2.resize(self.alpha, size, interpolation=interpolation).astype(np.float32), inverted_too=True
            )
        if self.comparison is Comparison.PICTURE:
            picture, mask = cv2.resize(self.bgr, size, interpolation=interpolation), None
        else:
            share = self.alpha.astype(np.float32)[:, :, None] / 255
            colors = cv2.resize(self.bgr * share, size, interpolation=interpolation)
            alpha = cv2.resize(share, size, interpolation=interpolation)
            picture = np.rint(colors / np.maximum(alpha, 1e-3)[:, :, None]).clip(0, 255).astype(np.uint8)
            mask = (ImageDecoder._opaque_pixels(np.rint(alpha * 255).astype(np.uint8)) > 0).astype(np.float32)
        if not color:
            picture = cv2.cvtColor(picture, cv2.COLOR_BGR2GRAY)
        return Template(picture.astype(np.float32), mask)


def similarity_map(screen: Screen, template: Template) -> np.ndarray:
    """Correlation (0-1) of *template* with *screen* at every position.

    Plain areas count as 0: correlation is undefined there, and rounding makes it arbitrary.
    """
    pixels, mask = template.pixels, template.mask
    height, width = pixels.shape[:2]
    shape = (screen.pixels.shape[0] - height + 1, screen.pixels.shape[1] - width + 1)
    count = height * width if mask is None else int(np.count_nonzero(mask))
    channels = len(screen.channels)
    weights = np.float32(1) if mask is None else mask if pixels.ndim == 2 else mask[:, :, None]
    kernel = ((pixels - (pixels * weights).sum(axis=(0, 1)) / max(count, 1)) * weights).astype(np.float32)
    energy = float((kernel**2).sum())
    picture = screen.pixels if channels > 1 else screen.channels[0][0]
    if min(shape) < 1 or count < Settings.MIN_PIXELS or energy < count:
        return np.zeros((1, 1), np.float32)

    layers = [layer for channel in screen.channels for layer in channel]
    if mask is None:
        (found,) = screen.correlations([(kernel, [picture])])
        sums = [_window_sums(layer, (width, height), shape) for layer in layers]
    else:
        found, *sums = screen.correlations([(kernel, [picture]), (mask, layers)])
    variance = np.zeros(shape, np.float32)
    for total, total_squares in zip(sums[::2], sums[1::2], strict=True):
        variance += total_squares - total * total / count
    scores = np.zeros(shape, np.float32)
    has_contrast = variance >= count * channels * Settings.MIN_STD_DEV**2
    np.divide(found, np.sqrt(np.maximum(variance, 1) * energy), out=scores, where=has_contrast)
    return np.abs(scores) if template.inverted_too else scores


def _window_sums(values: np.ndarray, size: tuple[int, int], shape: tuple[int, int]) -> np.ndarray:
    sums = cv2.boxFilter(values, cv2.CV_32F, size, anchor=(0, 0), normalize=False, borderType=cv2.BORDER_REFLECT)
    return sums[: shape[0], : shape[1]]


def peaks(scores: np.ndarray, threshold: float, size: tuple[int, int], limit: int) -> list[tuple[float, int, int]]:
    """The best *limit* places (score, x, y) from *threshold*, at least half an icon apart."""
    near = cv2.getStructuringElement(cv2.MORPH_RECT, (size[0] // 2 * 2 + 1, size[1] // 2 * 2 + 1))
    rows, columns = np.nonzero((scores >= threshold) & (scores == cv2.dilate(scores, near)))
    order = np.argsort(-scores[rows, columns], kind='stable')[:limit]
    return [(float(scores[rows[i], columns[i]]), int(columns[i]), int(rows[i])) for i in order]


class VerifiedSearch:
    """One search of *icon* on *screenshot* (BGR)."""

    def __init__(self, screenshot: np.ndarray, icon: Icon):
        self.screenshot = screenshot
        self.icon = icon
        self.gray = cv2.cvtColor(screenshot, cv2.COLOR_BGR2GRAY)
        self._preparing = Lock()
        self.levels: dict[int, SearchedScreen] = {}

    def _level(self, level: int) -> SearchedScreen:
        """The screenshot reduced by *level* (1: as it is)."""
        with self._preparing:
            if level not in self.levels:
                size = max(1, self.gray.shape[1] // level), max(1, self.gray.shape[0] // level)
                self.levels[level] = SearchedScreen(cv2.resize(self.gray, size, interpolation=cv2.INTER_AREA))
            return self.levels[level]

    def find(self, threshold: float) -> tuple[list[Hit], Hit | None]:
        """All places from *threshold*, best first; if there are none, the most similar place."""
        if not self.icon.searchable:
            log.info("Verified search - the icon has no structure to search for")
            return [], None
        hits = self._at_size(self._size(1.0))
        if hits and hits[0].score >= Settings.EXACT:
            log.info(f"Verified search - exact match at the original size ({hits[0].score:.3f})")
        else:
            for tuned in map_in_order(self._fine_tune, self._suggest()):
                hits.append(self._judge(tuned))
                if hits[-1].score >= Settings.PERFECT:
                    break
            best = max(hits, key=lambda hit: hit.score, default=None)
            if best and best.score >= threshold and best.size != self._size(1.0):
                hits += self._at_size(best.size)  # the icon may be there more than once
        ranked = without_overlaps(hits)
        found = [hit for hit in ranked if hit.score >= threshold]
        return found, ranked[0] if ranked and not found else None

    def _judge(self, hit: Hit) -> Hit:
        """*hit* with a score that forgives a changed border but not a different detail."""
        if self.icon.comparison is Comparison.SHAPE or hit.score < Settings.WORTH_JUDGING:
            return hit
        template = self.icon.template(hit.size, color=True)
        width, height = hit.size
        shown = self.screenshot[hit.y : hit.y + height, hit.x : hit.x + width].astype(np.float32)
        weights = np.ones((height, width), np.float32) if template.mask is None else template.mask.copy()
        if template.mask is None:  # what surrounds the icon in a crop
            border = max(1, round(Settings.BORDER * min(hit.size)))
            weights[:border] = weights[-border:] = weights[:, :border] = weights[:, -border:] = 0
        inside, difference = compare_details(shown, template.pixels, weights)
        # A place with another border counts as found, but never beats an exact copy
        score = max(hit.score, min(inside, Settings.EXACT)) if inside >= Settings.SAME_INSIDE else hit.score
        if difference > Settings.DETAIL_DIFFERENCE:
            log.info(f"Verified search - a detail differs at {hit.center} ({difference:.0f}, score {score:.3f})")
            score = min(score, Settings.LOOKALIKE_SCORE)
        return replace(hit, score=score)

    def _at_size(self, size: tuple[int, int]) -> list[Hit]:
        """All places where the icon is shown at exactly this size, best first."""
        with cpu_slots():
            suggested = self._suggest_size(size, Settings.MAX_HITS, level=1)
            hits = [self._judge(self._check(hit, margin=Settings.CHECK_MARGIN)) for hit in suggested]
        return sorted(hits, key=lambda hit: hit.score, reverse=True)

    def _suggest(self) -> list[Hit]:
        """Places worth a closer look over all sizes, best first."""
        smallest, largest = Settings.CROP_SCALES if self.icon.comparison is Comparison.PICTURE else Settings.FILE_SCALES
        steps = int(np.log(largest / smallest) / np.log(Settings.SCALE_STEP)) + 1
        sizes = [self._size(smallest * Settings.SCALE_STEP**step) for step in range(steps)]
        sizes = [size for size in dict.fromkeys(sizes) if min(size) >= Settings.MIN_SIDE]

        def suggest(size: tuple[int, int]) -> list[Hit]:
            with cpu_slots():
                return self._suggest_size(size, Settings.SUGGESTED_PER_SIZE)

        suggested = [hit for hits in map_in_order(suggest, sizes) for hit in hits]
        suggested.sort(key=lambda hit: hit.score, reverse=True)
        return suggested[: Settings.MAX_SUGGESTED]

    def _suggest_size(self, size: tuple[int, int], limit: int, level: int = 0) -> list[Hit]:
        """The best places for one size, from a comparison in gray on the screenshot reduced by *level* (0: choose)."""
        if size[0] > self.gray.shape[1] or size[1] > self.gray.shape[0]:
            return []
        level = level or max(n for n in Settings.LEVELS if n == 1 or min(size) >= n * Settings.MIN_REDUCED_SIDE)
        reduced = max(1, round(size[0] / level)), max(1, round(size[1] / level))
        scores = similarity_map(self._level(level), self.icon.template(reduced, color=False))
        found = peaks(scores, Settings.SUGGEST, reduced, limit)
        return [Hit(score, size[1] / self.icon.shape[0], x * level, y * level, size) for score, x, y in found]

    def _fine_tune(self, hit: Hit) -> Hit:
        """The best size and position near a suggested one."""
        with cpu_slots():
            tuned = [self._resized(hit, self._size(hit.scale * factor)) for factor in Settings.FINE_TUNING]
            best = max(tuned, key=lambda hit: hit.score)
            if best.score < Settings.WORTH_TUNING:
                return best
            # One pixel decides: an icon of 44x56 compared at 43x55 scores 0.85 instead of 0.99
            width, height = best.size
            nearby = [(width + dx, height + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if dx or dy]
            return max([best, *(self._resized(best, size) for size in nearby)], key=lambda hit: hit.score)

    def _resized(self, hit: Hit, size: tuple[int, int]) -> Hit:
        """*hit* compared at another size around the same center."""
        x, y = hit.x + (hit.size[0] - size[0]) // 2, hit.y + (hit.size[1] - size[1]) // 2
        return self._check(Hit(0, size[1] / self.icon.shape[0], x, y, size), margin=Settings.CHECK_MARGIN)

    def _size(self, scale: float) -> tuple[int, int]:
        """(width, height) of the icon at *scale*."""
        return max(1, round(self.icon.shape[1] * scale)), max(1, round(self.icon.shape[0] * scale))

    def _check(self, hit: Hit, margin: int) -> Hit:
        """*hit* with its score at full resolution (in color), moved by up to *margin* pixels to the best place."""
        color = self.icon.comparison is not Comparison.SHAPE
        left, top = max(0, hit.x - margin), max(0, hit.y - margin)
        around = (self.screenshot if color else self.gray)[
            top : max(0, hit.y) + hit.size[1] + margin, left : max(0, hit.x) + hit.size[0] + margin
        ]
        if around.shape[0] < hit.size[1] or around.shape[1] < hit.size[0]:
            return replace(hit, score=0.0)
        scores = similarity_map(Screen(around), self.icon.template(hit.size, color))
        _, score, _, (x, y) = cv2.minMaxLoc(scores)
        return replace(hit, score=score, x=left + x, y=top + y)


def compare_details(shown: np.ndarray, icon: np.ndarray, weights: np.ndarray) -> tuple[float, float]:
    """Correlation of two BGR pictures where *weights* is 1, and how much their most different detail differs.

    The brightness is adjusted first (a dimmed icon is the same icon). A pixel differs by as much as it
    is outside the range of its neighbors in *icon*, so edges that are smoothed differently do not count.
    """
    layers = weights[:, :, None]
    count = max(float(weights.sum()), 1)
    shown_mean, icon_mean = ((picture * layers).sum(axis=(0, 1)) / count for picture in (shown, icon))
    shown_centered, icon_centered = (shown - shown_mean) * layers, (icon - icon_mean) * layers
    common = float((shown_centered * icon_centered).sum())
    icon_energy, shown_energy = float((icon_centered**2).sum()), float((shown_centered**2).sum())
    if min(icon_energy, shown_energy) < count:
        return 0.0, 0.0
    contrast = max(common / icon_energy, 0.05)
    adjusted = (shown - shown_mean) / contrast + icon_mean
    neighbors = np.ones((3, 3), np.uint8)
    outside = np.maximum(adjusted - cv2.dilate(icon, neighbors), cv2.erode(icon, neighbors) - adjusted)
    difference = cv2.boxFilter(np.maximum(outside, 0).max(axis=2) * weights, -1, (3, 3))
    return common / float(np.sqrt(icon_energy * shown_energy)), float(difference.max())


def without_overlaps(hits: list[Hit]) -> list[Hit]:
    """Best first, without those whose center lies in a better one (or the other way round)."""
    kept: list[Hit] = []
    for hit in sorted(hits, key=lambda hit: hit.score, reverse=True):
        if not any(_same_place(hit, better) for better in kept):
            kept.append(hit)
    return kept


def _same_place(a: Hit, b: Hit) -> bool:
    (ax, ay), (bx, by) = a.center, b.center
    return abs(ax - bx) < max(a.size[0], b.size[0]) / 2 and abs(ay - by) < max(a.size[1], b.size[1]) / 2


def find_icon(screenshot_bytes: bytes, icon_bytes: bytes, threshold: float = Settings.THRESHOLD) -> dict[str, Any]:
    """All places where the icon is shown, best first, in the format of the ``find_icon`` tool.

    Without any, ``near_miss`` is the most similar place: a hint for the user, not a match.
    """
    icon = Icon(*ImageDecoder.decode_icon(icon_bytes))
    screenshot, _ = ImageDecoder.decode_images(screenshot_bytes, icon_bytes)
    hits, near_miss = VerifiedSearch(screenshot, icon).find(threshold)
    log.info(f"Verified search ({icon.comparison.value}) found {len(hits)} place(s) from {threshold}")
    result = {
        'locations': [hit.center for hit in hits],
        'similarities': [hit.score for hit in hits],
        'methods': [METHOD] * len(hits),
        'contributing_methods': [[METHOD]] * len(hits),
        'sizes': [list(hit.size) for hit in hits],
        'method_used': METHOD if hits else 'no_matches',
    }
    if near_miss and near_miss.score >= Settings.NEAR_MISS:
        result['near_miss'] = {
            'location': near_miss.center,
            'similarity': near_miss.score,
            'size': list(near_miss.size),
        }
    return result
