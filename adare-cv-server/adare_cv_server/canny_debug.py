"""Debug images of the Canny edge stage (``--debug-output-dir``)."""

import logging
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from .constants import DebugConstants
from .image_processing import FeatureMatchingResult

log = logging.getLogger(__name__)


def save_canny_debug_images(
    output_dir: str | Path,
    *,
    screenshot_edges: np.ndarray,
    icon_edges: np.ndarray,
    found: FeatureMatchingResult,
    screenshot_bgr: np.ndarray,
    icon_bgr: np.ndarray,
    best_scale: float,
    early_termination: bool,
) -> None:
    """Save debug visualizations of one Canny edge search.

    Saves 5 images:
    1. Screenshot edges (grayscale)
    2. Icon edges (grayscale)
    3. Screenshot with match boxes (BGR with annotations)
    4. Side-by-side comparison (edges | original)
    5. Icon at best scale with edges overlay

    Args:
        output_dir: Folder for the images, created if missing
        screenshot_edges: Edge map of screenshot
        icon_edges: Edge map of icon template
        found: The matches
        screenshot_bgr: Original screenshot (BGR)
        icon_bgr: Original icon (BGR)
        best_scale: Scale that produced best match
        early_termination: Whether early termination was triggered
    """
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    try:
        # Ensure output directory exists
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        # 1. Save screenshot edges (grayscale)
        screenshot_edges_path = output_dir / f"canny_edges_screenshot_{timestamp}.png"
        cv2.imwrite(str(screenshot_edges_path), screenshot_edges)
        log.info(f"Saved screenshot edges to {screenshot_edges_path}")

        # 2. Save icon edges (grayscale)
        icon_edges_path = output_dir / f"canny_edges_icon_{timestamp}.png"
        cv2.imwrite(str(icon_edges_path), icon_edges)
        log.info(f"Saved icon edges to {icon_edges_path}")

        # 3. Save screenshot with match boxes (annotated)
        annotated = screenshot_bgr.copy()
        icon_h, icon_w = icon_edges.shape

        # Draw all matches
        for location, similarity in zip(found.locations, found.similarities, strict=True):
            center_x, center_y = location

            # Calculate box corners (scaled icon size)
            scaled_w = int(icon_w * best_scale)
            scaled_h = int(icon_h * best_scale)
            x1 = int(center_x - scaled_w // 2)
            y1 = int(center_y - scaled_h // 2)
            x2 = int(center_x + scaled_w // 2)
            y2 = int(center_y + scaled_h // 2)

            # Draw green box
            cv2.rectangle(
                annotated, (x1, y1), (x2, y2), DebugConstants.MATCH_BOX_COLOR, DebugConstants.MATCH_BOX_THICKNESS
            )

            # Draw similarity score above box
            score_text = f"{similarity:.2f} @{best_scale:.1f}x"
            cv2.putText(
                annotated,
                score_text,
                (x1, y1 - 5),
                DebugConstants.TEXT_FONT,
                DebugConstants.TEXT_SCALE,
                DebugConstants.TEXT_COLOR,
                DebugConstants.TEXT_THICKNESS,
            )

        # Add summary in top-left corner
        summary_text = f"Stage 0: {len(found.locations)} matches found"
        cv2.putText(annotated, summary_text, (10, 30), DebugConstants.TEXT_FONT, 0.7, DebugConstants.SUMMARY_COLOR, 2)

        # Add early termination indicator if applicable
        if early_termination:
            cv2.putText(
                annotated, "EARLY TERM", (10, 60), DebugConstants.TEXT_FONT, 0.7, DebugConstants.EARLY_TERM_COLOR, 2
            )

        matches_path = output_dir / f"canny_matches_{timestamp}.png"
        cv2.imwrite(str(matches_path), annotated)
        log.info(f"Saved annotated matches to {matches_path}")

        # 4. Save side-by-side comparison (edges | original)
        # Convert edges to BGR for concatenation
        screenshot_edges_bgr = cv2.cvtColor(screenshot_edges, cv2.COLOR_GRAY2BGR)
        comparison = np.hstack([screenshot_edges_bgr, screenshot_bgr])

        comparison_path = output_dir / f"canny_comparison_{timestamp}.png"
        cv2.imwrite(str(comparison_path), comparison)
        log.info(f"Saved edge comparison to {comparison_path}")

        # 5. Save icon at best scale with edges overlay
        # Scale icon to best match size
        scaled_w = int(icon_w * best_scale)
        scaled_h = int(icon_h * best_scale)

        if scaled_w > 0 and scaled_h > 0:
            # Resize icon
            scaled_icon_bgr = cv2.resize(icon_bgr, (scaled_w, scaled_h), interpolation=cv2.INTER_LINEAR)

            # Resize and re-threshold edges
            scaled_icon_edges = cv2.resize(icon_edges, (scaled_w, scaled_h), interpolation=cv2.INTER_LINEAR)
            _, scaled_icon_edges = cv2.threshold(scaled_icon_edges, 128, 255, cv2.THRESH_BINARY)

            # Create overlay: green edges on original icon
            overlay = scaled_icon_bgr.copy()
            overlay[scaled_icon_edges > 0] = DebugConstants.MATCH_BOX_COLOR

            # Blend: 70% original + 30% overlay
            blended = cv2.addWeighted(scaled_icon_bgr, 0.7, overlay, 0.3, 0)

            best_scale_path = output_dir / f"canny_best_scale_{timestamp}.png"
            cv2.imwrite(str(best_scale_path), blended)
            log.info(f"Saved best scale visualization to {best_scale_path}")

        log.info(f"Canny edge debug output complete ({timestamp})")

    except (cv2.error, OSError, ValueError) as e:
        log.warning(f"Failed to save Canny edge debug images: {e}")
