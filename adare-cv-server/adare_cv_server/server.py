"""Adare CV Server - Computer vision and OCR capabilities."""

import asyncio
import base64
import hashlib
import logging
import os
from collections.abc import Callable
from contextlib import nullcontext
from contextvars import copy_context
from typing import Any, NamedTuple

import click
import cv2
from fastmcp import FastMCP

from . import verified_search
from .constants import (
    DEFAULT_HOST,
    DEFAULT_MAX_RESULTS,
    DEFAULT_PORT,
    MCP_PATH,
    CVConstants,
    OCRProfiles,
    VerifiedSearchConstants,
)
from .copies import add_equal_copies
from .exceptions import FeatureMatchingError, ImageDecodingError, OCRProcessingError
from .feature_matching import CannyEdgeMatcher, MultiScaleTemplateMatcher, ORBMatcher, SIFTMatcher, TemplateMatcher
from .image_processing import (
    DetectionMatch,
    FeatureMatchingResult,
    IconComplexityAnalyzer,
    ImageDecoder,
    non_maximum_suppression,
    shared_decodes,
)
from .ocr_engines import configure_engine, get_engine, package_version
from .ocr_processing import _OCR_EXECUTOR, TextDetector
from .result_cache import ResultCache
from .scale_search import cpu_slots, map_in_order

log = logging.getLogger(__name__)

mcp = FastMCP(name="adare-cv-server")


# ========== Aggregation Helper Functions ==========


def _normalize_similarity(similarity: float, method: str) -> float:
    """Normalize similarity scores to 0.0-1.0 range.

    SIFT returns match count (unbounded), so we normalize it.
    Other methods already return 0.0-1.0 similarities.

    Args:
        similarity: Raw similarity score
        method: Detection method name

    Returns:
        Normalized similarity (0.0-1.0)
    """
    if method == 'sift':
        # SIFT returns match count - normalize to 0.0-1.0
        # 20+ matches = 1.0 confidence (exceptional match)
        return min(1.0, similarity / CVConstants.SIFT_NORMALIZATION_THRESHOLD)
    # Already normalized (template, canny_edge, multiscale_template, orb)
    return similarity


def _get_method_weight(method: str) -> float:
    """Get method weight for aggregation.

    Args:
        method: Detection method name

    Returns:
        Weight (0.0-1.0), defaults to 0.8 for unknown methods
    """
    return CVConstants.METHOD_WEIGHTS.get(method, 0.8)


def _estimate_match_size(scale: float, original_icon_size: tuple[int, int]) -> tuple[int, int]:
    """Estimate bounding box size for a match at a given scale.

    Args:
        scale: Detected scale (1.0 = original size)
        original_icon_size: Original icon dimensions (width, height)

    Returns:
        Estimated size (width, height) at detected scale
    """
    original_w, original_h = original_icon_size
    return (int(original_w * scale), int(original_h * scale))


def _aggregate_matches(
    all_matches: list[DetectionMatch], max_results: int, icon_size: tuple[int, int]
) -> dict[str, Any]:
    """Aggregate matches from multiple detection methods.

    Applies global NMS to remove cross-method duplicates, then groups
    matches by location and tracks contributing methods.

    Args:
        all_matches: All detection matches from all methods
        max_results: Maximum number of results to return
        icon_size: Original icon size (width, height)

    Returns:
        Dict with structure:
            - locations: List of final (x, y) centers
            - similarities: List of weighted similarities
            - methods: List of primary method names
            - contributing_methods: List of all methods per location
            - method_used: "aggregated" (or method name if single)
    """
    if not all_matches:
        return {
            'locations': [],
            'similarities': [],
            'methods': [],
            'contributing_methods': [],
            'method_used': 'no_matches',
        }

    log.info(f"Aggregating {len(all_matches)} matches from {len(set(m.method for m in all_matches))} methods")

    # Extract data for NMS
    locations = [m.location for m in all_matches]
    weighted_sims = [m.weighted_similarity for m in all_matches]
    sizes = [m.size if m.size != (0, 0) else _estimate_match_size(m.scale, icon_size) for m in all_matches]

    # Apply global NMS to remove cross-method duplicates
    kept = non_maximum_suppression(locations, weighted_sims, sizes, overlap_threshold=CVConstants.NMS_OVERLAP_THRESHOLD)
    log.info(f"After global NMS: {len(kept)} matches (suppressed {len(all_matches) - len(kept)} duplicates)")

    methods_at = {}
    for match in all_matches:
        methods_at.setdefault(match.location, set()).add(match.method)

    # Best first. Boxes of different sizes around one center all pass the NMS, but they are
    # the same click point: only the best one is reported, with its own box.
    best_at = {}
    for i in sorted(kept, key=lambda i: weighted_sims[i], reverse=True):
        best_at.setdefault(locations[i], i)

    sorted_results = [
        (
            location,
            weighted_sims[i],
            all_matches[i].method,
            sorted(methods_at[location]),
            [int(sizes[i][0]), int(sizes[i][1])],
        )
        for location, i in best_at.items()
    ]

    # Limit to max_results
    if max_results and len(sorted_results) > max_results:
        sorted_results = sorted_results[:max_results]

    final_locations, final_similarities, final_methods, final_contributing_methods, final_sizes = map(
        list, zip(*sorted_results, strict=True)
    )

    # Determine method_used
    unique_methods = set(final_methods)
    if len(unique_methods) == 1:
        method_used = list(unique_methods)[0]
    else:
        method_used = "aggregated"

    # Log top 3 matches with contributing methods
    top_matches = min(3, len(final_locations))
    if top_matches > 0:
        log.info(f"Top {top_matches} matches:")
        for i in range(top_matches):
            methods_str = ', '.join(final_contributing_methods[i])
            log.info(
                f"  {i + 1}. {final_locations[i]} - similarity: {final_similarities[i]:.3f}, "
                f"primary: {final_methods[i]}, contributors: [{methods_str}]"
            )

    return {
        'locations': final_locations,
        'similarities': final_similarities,
        'methods': final_methods,
        'contributing_methods': final_contributing_methods,
        # Matched box size (width, height) per location, at the detected scale.
        # Additive: hosts that predate it fall back to the template's native size.
        'sizes': final_sizes,
        'method_used': method_used,
    }


@mcp.tool()
async def find_icon(
    icon_base64: str,
    screenshot_base64: str,
    offset_x: int = 0,
    offset_y: int = 0,
    threshold: float = CVConstants.DEFAULT_TEMPLATE_THRESHOLD,
    max_results: int = DEFAULT_MAX_RESULTS,
    use_sift: bool = True,
    sift_min_matches: int = 4,
    sift_ratio: float = 0.8,
    use_orb: bool = True,
    orb_min_matches: int = 2,
    orb_max_matches: int = 10,
    orb_distance_threshold: float = 80.0,
) -> dict[str, Any]:
    """Find icon locations in provided screenshot data using base64 encoded icon.

    Multi-Method Aggregated Detection Pipeline:
        Stage 0: Canny edge-based multi-scale template matching
                 → Lighting-invariant detection using structural outlines
        Stage 1: Multi-scale template matching (0.9 threshold, 0.1-10.0x scale)
                 → Pixel-exact matching across extreme scale range
        Stage 2: Laplacian variance gatekeeper
                 → Determines if icon is complex enough for ORB
        Stage 3: ORB feature matching (textured icons only)
                 → Handles scaled/rotated complex icons
        Stage 4: SIFT fallback
                 → Most robust for gradient/complex icons
        Stage 5: Template matching at 0.75 threshold (catch-all)
                 → Relaxed threshold for difficult cases

    All applicable methods run and results are aggregated using weighted confidences.
    Global NMS removes cross-method duplicates.

    ``equal_to_best`` has the indices of the best match and of all places that show the same picture.

    These stages run only with ``ADARE_ICON_SEARCH=stages``. The default is one search with a check at
    full resolution (see verified_search.py), for which the options of the stages have no effect.
    """
    params = (
        threshold,
        max_results,
        use_sift,
        sift_min_matches,
        sift_ratio,
        use_orb,
        orb_min_matches,
        orb_max_matches,
        orb_distance_threshold,
    )
    find = _find_icon_verified if _uses_verified_search() else _find_icon_sync
    images = [hashlib.sha256(image.encode()).hexdigest() for image in (icon_base64, screenshot_base64)]
    # The pipeline is seconds of CPU-bound OpenCV work; the cache runs it off the event loop
    # so concurrent requests (and the MCP transport itself) are not stalled.
    result = await _icon_cache.get_or_compute(
        f"{find.__name__}:{images}:{params}",
        lambda: find(icon_base64, screenshot_base64, 0, 0, *params),
        keep=lambda found: 'error' not in found,
    )
    return _with_offset(result, offset_x, offset_y)


# A wait_until or verify that polls an unchanged screen asks for the same search again and again
_icon_cache = ResultCache('Icon', CVConstants.ICON_CACHE_SIZE)


def _with_offset(result: dict[str, Any], offset_x: int, offset_y: int) -> dict[str, Any]:
    """A copy of *result* with its locations moved by the offset."""
    moved = {**result, 'locations': [(x + offset_x, y + offset_y) for x, y in result.get('locations', [])]}
    if near_miss := result.get('near_miss'):
        x, y = near_miss['location']
        moved['near_miss'] = {**near_miss, 'location': (x + offset_x, y + offset_y)}
    return moved


def _uses_verified_search() -> bool:
    """Whether to use the search of :mod:`verified_search` (default) or the stages (``ADARE_ICON_SEARCH=stages``)."""
    selected = os.environ.get('ADARE_ICON_SEARCH') or 'verified'
    if selected not in ('stages', 'verified'):
        raise ValueError(f"ADARE_ICON_SEARCH must be 'stages' or 'verified', not '{selected}'")
    return selected == 'verified'


@shared_decodes()
def _find_icon_verified(
    icon_base64: str,
    screenshot_base64: str,
    offset_x: int,
    offset_y: int,
    threshold: float,
    max_results: int,
    *_stage_options: Any,
) -> dict[str, Any]:
    """:func:`find_icon` with the verified search (runs in a worker thread)."""
    try:
        images = base64.b64decode(screenshot_base64), ImageDecoder.preprocess_icon(base64.b64decode(icon_base64))
        found = verified_search.find_icon(*images, max(threshold, VerifiedSearchConstants.THRESHOLD))
        screenshot, _, mask = ImageDecoder.decode_images_with_alpha(*images)
    except (ImageDecodingError, cv2.error, ValueError) as e:  # ValueError: also invalid base64
        log.error(f"Icon search failed: {e}")
        return {"error": f"Icon search failed: {e}", "locations": [], "similarities": [], "method_used": "error"}
    if max_results:
        for key in ('locations', 'similarities', 'methods', 'contributing_methods', 'sizes'):
            found[key] = found[key][:max_results]
    return _with_offset(add_equal_copies(found, screenshot, mask), offset_x, offset_y)


class Stage(NamedTuple):
    """One detection method of the pipeline."""

    name: str
    find: Callable[[], FeatureMatchingResult]
    searches_scales: bool = False  # its threads take their CPU slots themselves


def _run_stages(stages: list[Stage], icon_size: tuple[int, int]) -> list[DetectionMatch]:
    """All matches in the order of *stages*, on which the global NMS depends when similarities are equal.

    The stages are independent and run at the same time, unless ``ADARE_CV_PARALLEL_STAGES=0``.
    """
    threads = 1 if os.environ.get('ADARE_CV_PARALLEL_STAGES') == '0' else len(stages)
    # Each stage gets a copy of the context, through which it shares the decoded images
    jobs = [(copy_context(), stage) for stage in stages]
    results = map_in_order(lambda job: job[0].run(_run_stage, job[1], icon_size), jobs, threads)
    return [match for matches in results for match in matches]


def _run_stage(stage: Stage, icon_size: tuple[int, int]) -> list[DetectionMatch]:
    """The weighted matches of one stage; a stage that fails finds nothing and does not stop the others."""
    name = stage.name
    log.info(f"{name} starting")
    try:
        with nullcontext() if stage.searches_scales else cpu_slots():
            result = stage.find()
    except (FeatureMatchingError, cv2.error, ValueError) as e:
        log.warning(f"{name} failed: {e}")
        return []
    except Exception as e:
        log.warning(f"{name} unexpected error: {e}", exc_info=True)
        return []

    log.info(f"{name} found {len(result.locations)} match(es)")
    weight = _get_method_weight(result.method)
    matches = []
    for location, raw_similarity, scale, size in zip(
        result.locations, result.similarities, result.scales, result.sizes, strict=True
    ):
        similarity = _normalize_similarity(raw_similarity, result.method)
        matches.append(
            DetectionMatch(
                location=location,
                similarity=similarity,
                method=result.method,
                scale=scale,
                size=size if size != (0, 0) else _estimate_match_size(scale, icon_size),
                weighted_similarity=similarity * weight,
            )
        )
    return matches


def _is_textured(screenshot_bytes: bytes, icon_bytes: bytes) -> bool:
    """Stage 2: whether the icon has enough texture for ORB."""
    try:
        _, icon_img = ImageDecoder.decode_images(screenshot_bytes, icon_bytes)
        textured = IconComplexityAnalyzer.should_use_orb(cv2.cvtColor(icon_img, cv2.COLOR_BGR2GRAY))
    except (ImageDecodingError, cv2.error, ValueError) as e:
        log.warning(f"Stage 2 complexity check failed: {e}, skipping ORB")
        return False
    log.info(f"Stage 2 - icon is {'textured' if textured else 'flat, skipping Stage 3 (ORB)'}")
    return textured


# Each stage decodes the same screenshot/icon bytes; shared_decodes() lets them reuse one decode.
@shared_decodes()
def _find_icon_sync(
    icon_base64: str,
    screenshot_base64: str,
    offset_x: int = 0,
    offset_y: int = 0,
    threshold: float = CVConstants.DEFAULT_TEMPLATE_THRESHOLD,
    max_results: int = DEFAULT_MAX_RESULTS,
    use_sift: bool = True,
    sift_min_matches: int = 4,
    sift_ratio: float = 0.8,
    use_orb: bool = True,
    orb_min_matches: int = 2,
    orb_max_matches: int = 10,
    orb_distance_threshold: float = 80.0,
) -> dict[str, Any]:
    """Synchronous body of :func:`find_icon` (runs in a worker thread)."""
    try:
        log.info(f"Starting aggregated detection pipeline (SIFT: {use_sift}, ORB: {use_orb})")
        screenshot_bytes = base64.b64decode(screenshot_base64)
        icon_bytes = base64.b64decode(icon_base64)

        # Preprocess icon once (SVG→PNG conversion + trimming if needed)
        # This ensures all stages use the same preprocessed icon
        icon_bytes = ImageDecoder.preprocess_icon(icon_bytes)

        # Decode images with alpha channel preservation for masked matching
        screenshot_img, icon_img, icon_mask = ImageDecoder.decode_images_with_alpha(screenshot_bytes, icon_bytes)

        log.info(
            f"Decoded images - screenshot: {screenshot_img.shape}, "
            f"icon: {icon_img.shape}, mask: {icon_mask.shape if icon_mask is not None else 'None'}"
        )

        # Get original icon size for scale estimation
        icon_h, icon_w = icon_img.shape[:2]
        icon_size = (icon_w, icon_h)

        stages = [
            Stage(
                "Stage 0 (Canny edge)",
                lambda: CannyEdgeMatcher.find_icon_locations(
                    screenshot_bytes,
                    icon_bytes,
                    threshold=CVConstants.CANNY_EDGE_THRESHOLD,
                    fallback_threshold=CVConstants.CANNY_EDGE_FALLBACK_THRESHOLD,
                ),
                searches_scales=True,
            ),
            Stage(
                "Stage 1 (multi-scale template)",
                lambda: MultiScaleTemplateMatcher.find_icon_locations(
                    screenshot_bytes, icon_bytes, icon_mask=icon_mask
                ),
                searches_scales=True,
            ),
        ]
        if use_orb and _is_textured(screenshot_bytes, icon_bytes):
            stages.append(
                Stage(
                    "Stage 3 (ORB)",
                    lambda: ORBMatcher.find_icon_locations(
                        screenshot_bytes, icon_bytes, orb_min_matches, orb_max_matches, orb_distance_threshold
                    ),
                )
            )
        if use_sift:
            stages.append(
                Stage(
                    "Stage 4 (SIFT)",
                    lambda: SIFTMatcher.find_icon_locations(screenshot_bytes, icon_bytes, sift_min_matches, sift_ratio),
                )
            )
        stages.append(
            Stage(
                "Stage 5 (template)",
                lambda: TemplateMatcher.find_icon_locations(
                    screenshot_bytes, icon_bytes, threshold, icon_mask=icon_mask
                ),
            )
        )
        all_matches = _run_stages(stages, icon_size)

        # ========== Aggregate All Results ==========
        if all_matches:
            aggregated = _aggregate_matches(all_matches, max_results, icon_size)

            log.info(f"Final result: {len(aggregated['locations'])} unique matches after aggregation")
            aggregated = add_equal_copies(aggregated, screenshot_img, icon_mask)
            return _with_offset(aggregated, offset_x, offset_y)
        log.info("No matches from any method")
        return {
            'locations': [],
            'similarities': [],
            'methods': [],
            'contributing_methods': [],
            'method_used': 'no_matches',
        }

    except (ImageDecodingError, base64.binascii.Error, ValueError) as e:
        log.error(f"Icon search input error: {e}")
        return {"error": f"Invalid input data: {str(e)}", "matches": []}
    except Exception as e:
        log.error(f"Icon search failed: {e}", exc_info=True)
        return {"error": f"Icon search failed: {str(e)}", "locations": [], "similarities": [], "method_used": "error"}


@mcp.tool()
async def get_all_text(
    screenshot_base64: str, offset_x: int = 0, offset_y: int = 0, format: str = "json"
) -> dict[str, Any]:
    """Get all detected text from screenshot data. Format can be 'json' or 'csv'."""
    try:
        screenshot_bytes = base64.b64decode(screenshot_base64)
        return await TextDetector.get_all_text(screenshot_bytes, offset_x, offset_y, format)
    except (OCRProcessingError, ImageDecodingError, base64.binascii.Error, ValueError) as e:
        log.error(f"Text detection input error: {e}")
        return {"error": f"Invalid input data: {str(e)}", "matches": []}
    except Exception as e:
        log.error(f"Get all text failed: {e}", exc_info=True)
        return {"error": f"Get all text failed: {str(e)}", "all_text": []}


@mcp.tool()
async def find_text(
    text: str,
    screenshot_base64: str,
    offset_x: int = 0,
    offset_y: int = 0,
    format: str = "json",
    match_mode: str = "substring",
    regex_flags: list[str] | None = None,
    allow_missing_chars: bool | str | list[str] | None = None,
    max_missing: int | None = None,
    min_similarity: float | None = None,
    case_sensitive: bool = False,
) -> dict[str, Any]:
    """Find text locations in provided screenshot data with advanced matching.

    Args:
        text: Text or pattern to search for
        screenshot_base64: Base64 encoded screenshot
        offset_x: X offset to add to coordinates
        offset_y: Y offset to add to coordinates
        format: Output format ("json" or "csv")
        match_mode: Matching mode ("substring", "regex", "fuzzy", "regex_fuzzy")
        regex_flags: List of regex flag names (IGNORECASE, MULTILINE, DOTALL, VERBOSE)
        allow_missing_chars: Allowed missing characters (fuzzy mode):
            - True: Allow any character to be missing
            - ".": Only allow this specific character to be missing
            - [".", ","]: Only allow these characters to be missing
        max_missing: Max missing chars allowed (requires allow_missing_chars)
        min_similarity: Minimum similarity ratio 0.0-1.0
        case_sensitive: Enable case-sensitive matching

    Returns:
        Dictionary with locations and confidences
    """
    try:
        screenshot_bytes = base64.b64decode(screenshot_base64)
        return await TextDetector.find_text(
            text,
            screenshot_bytes,
            offset_x,
            offset_y,
            format,
            match_mode,
            regex_flags,
            allow_missing_chars,
            max_missing,
            min_similarity,
            case_sensitive,
        )
    except (OCRProcessingError, ImageDecodingError, base64.binascii.Error, ValueError) as e:
        log.error(f"Text search input error: {e}")
        return {"error": f"Invalid input data: {str(e)}", "matches": []}
    except Exception as e:
        log.error(f"Text search failed: {e}", exc_info=True)
        return {"error": f"Text search failed: {str(e)}", "locations": []}


@mcp.tool()
async def get_engine_info() -> dict[str, Any]:
    """Describe the OCR engine this server runs: profile, engine and package versions,
    model names + sha256, parameters, language, leading-glyph tolerance, server version.

    Loads (and verifies) the pinned models first, so a model problem surfaces here
    rather than at the first click. Clients record the result per run (ocr.yml).
    """
    engine = get_engine()
    try:
        await asyncio.get_running_loop().run_in_executor(_OCR_EXECUTOR, engine.load)
    except OCRProcessingError as e:
        log.error(f"OCR engine failed to load: {e}")
        return {"error": f"OCR engine failed to load: {e}", **engine.fingerprint()}
    info = engine.fingerprint()
    info["versions"] = {
        **info.get("versions", {}),
        "adare-cv-server": package_version("adare-cv-server"),
    }
    return info


def create_server():
    """Create the FastMCP server instance."""
    return mcp


@click.command()
@click.option('--port', type=int, default=DEFAULT_PORT, help='Port to run the MCP server on.')
@click.option('--host', type=str, default=DEFAULT_HOST, help='Host to bind the server to.')
@click.option('--debug', is_flag=True, help='Enable debug logging.')
@click.option(
    '--debug-output-dir', type=click.Path(file_okay=False, dir_okay=True), help='Directory for debug output images.'
)
@click.option(
    '--exit-with-parent', is_flag=True, help='Exit when the process that started the server is gone (no orphans).'
)
@click.option(
    '--ocr-engine',
    type=click.Choice(OCRProfiles.ENGINES),
    default=None,
    help=f'OCR engine (default: $ADARE_OCR_ENGINE or {OCRProfiles.DEFAULT_ENGINE}).',
)
@click.option(
    '--ocr-lang',
    type=click.Choice(OCRProfiles.LANGS),
    default=None,
    help=f'OCR recognition language for rapidocr (default: $ADARE_OCR_LANG or {OCRProfiles.DEFAULT_LANG}).',
)
def main(
    port: int,
    host: str,
    debug: bool,
    debug_output_dir: str = None,
    exit_with_parent: bool = False,
    ocr_engine: str | None = None,
    ocr_lang: str | None = None,
) -> None:
    """Start the Adare CV server."""

    # Configure logging
    log_level = logging.DEBUG if debug else logging.INFO
    logging.basicConfig(level=log_level, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')

    log.info(f"Starting Adare CV server on {host}:{port}")
    configure_engine(ocr_engine, ocr_lang)

    log.info(f"Icon search: {'verified' if _uses_verified_search() else 'stages'}")

    if exit_with_parent:
        from .parent_watch import exit_when_parent_dies

        exit_when_parent_dies()

    if debug_output_dir:
        from pathlib import Path

        output_path = Path(debug_output_dir)
        output_path.mkdir(parents=True, exist_ok=True)
        log.info(f"Debug output enabled. Saving images to: {output_path}")
        TextDetector.set_debug_output_dir(output_path)
        CannyEdgeMatcher.set_debug_output_dir(output_path)

    try:
        # Run FastMCP server
        mcp.run(transport="streamable-http", host=host, port=port, path=MCP_PATH)
    except Exception as e:
        log.error(f"CV server failed to start: {e}", exc_info=True)
        raise


if __name__ == "__main__":
    main()
