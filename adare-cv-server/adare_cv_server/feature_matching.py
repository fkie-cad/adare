"""Feature matching algorithms for icon detection."""

import logging
from pathlib import Path

import cv2
import numpy as np
from sklearn.cluster import DBSCAN

from .canny_debug import save_canny_debug_images
from .constants import CVConstants
from .exceptions import HomographyCalculationError, ImageDecodingError
from .image_processing import FeatureMatchingResult, HomographyCalculator, ImageDecoder
from .scale_search import ScalePeaks, best_matches, scaled_size, search_scales

log = logging.getLogger(__name__)


class SIFTMatcher:
    """SIFT-based feature matching for icon detection."""

    @staticmethod
    def find_icon_locations(
        screenshot_bytes: bytes,
        icon_bytes: bytes,
        min_matches: int = CVConstants.SIFT_MIN_MATCHES,
        ratio_threshold: float = CVConstants.SIFT_RATIO_THRESHOLD,
    ) -> FeatureMatchingResult:
        """Find icon locations using SIFT feature matching - scale invariant."""
        log.info(f"SIFT detection starting with min_matches={min_matches}, ratio_threshold={ratio_threshold}")

        try:
            # Decode images
            decoded = ImageDecoder.decode_images(screenshot_bytes, icon_bytes)
        except ImageDecodingError as e:
            log.error(f"SIFT: {e}")
            return FeatureMatchingResult([], [], "sift")

        screenshot_img, icon_img = decoded
        screenshot_gray, icon_gray = ImageDecoder.convert_to_grayscale(screenshot_img, icon_img)

        # Extract screenshot shape for bounds checking
        screenshot_shape = screenshot_gray.shape  # (height, width)

        # Initialize SIFT detector
        sift = cv2.SIFT_create()

        # Find keypoints and descriptors
        kp1, des1 = sift.detectAndCompute(icon_gray, None)
        kp2, des2 = sift.detectAndCompute(screenshot_gray, None)

        log.info(f"Icon keypoints: {len(kp1) if kp1 else 0}, Screenshot keypoints: {len(kp2) if kp2 else 0}")

        if des1 is None or des2 is None:
            log.warning("No descriptors found - images may be too simple or uniform")
            return FeatureMatchingResult([], [], "sift")

        # Match features
        matcher = cv2.BFMatcher()
        matches = matcher.knnMatch(des1, des2, k=2)

        log.info(f"Initial matches found: {len(matches)}")

        # Apply Lowe's ratio test
        good_matches = SIFTMatcher._apply_ratio_test(matches, ratio_threshold)

        log.info(f"Good matches after ratio test: {len(good_matches)} (need >= {min_matches})")

        if len(good_matches) >= min_matches:
            # Get matched keypoints
            src_pts = np.float32([kp1[m.queryIdx].pt for m in good_matches]).reshape(-1, 1, 2)
            dst_pts = np.float32([kp2[m.trainIdx].pt for m in good_matches]).reshape(-1, 1, 2)

            # Calculate center using homography
            try:
                found = HomographyCalculator.locate_icon(
                    src_pts, dst_pts, icon_gray.shape, screenshot_shape=screenshot_shape
                )
                if found is None:
                    log.info("SIFT homography center rejected (out of bounds), no match")
                else:
                    center, scale = found
                    log.info(f"SIFT match found at center: {center}, scale {scale:.2f}x")
                    return FeatureMatchingResult([center], [float(len(good_matches))], "sift", scales=[scale])
            except HomographyCalculationError as e:
                log.warning(f"{e}")
        else:
            log.info("Not enough good matches for reliable detection")

        return FeatureMatchingResult([], [], "sift")

    @staticmethod
    def _apply_ratio_test(matches: list, ratio_threshold: float) -> list:
        """Apply Lowe's ratio test to filter good matches."""
        good_matches = []
        for match_pair in matches:
            if len(match_pair) == 2:
                m, n = match_pair
                if m.distance < ratio_threshold * n.distance:
                    good_matches.append(m)
        return good_matches


class ORBMatcher:
    """ORB-based feature matching for icon detection."""

    @staticmethod
    def find_icon_locations(
        screenshot_bytes: bytes,
        icon_bytes: bytes,
        min_matches: int = CVConstants.ORB_MIN_MATCHES,
        max_matches: int = CVConstants.ORB_MAX_MATCHES,
        distance_threshold: float = CVConstants.ORB_DISTANCE_THRESHOLD,
    ) -> FeatureMatchingResult:
        """Find multiple icon locations using ORB feature matching."""
        log.info(
            f"ORB detection starting with min_matches={min_matches}, max_matches={max_matches}, distance_threshold={distance_threshold}"
        )

        # Decode images
        decoded = ImageDecoder.decode_images(screenshot_bytes, icon_bytes)
        if decoded is None:
            return FeatureMatchingResult([], [], "orb")

        screenshot_img, icon_img = decoded
        screenshot_gray, icon_gray = ImageDecoder.convert_to_grayscale(screenshot_img, icon_img)

        # Extract screenshot shape for bounds checking
        screenshot_shape = screenshot_gray.shape  # (height, width)

        # Initialize ORB detector with adaptive parameters
        orb = ORBMatcher._create_orb_detector(icon_gray)

        # Find keypoints and descriptors
        kp1, des1 = orb.detectAndCompute(icon_gray, None)
        kp2, des2 = orb.detectAndCompute(screenshot_gray, None)

        log.info(f"Icon keypoints: {len(kp1) if kp1 else 0}, Screenshot keypoints: {len(kp2) if kp2 else 0}")

        if des1 is None or des2 is None:
            log.warning("No descriptors found - images may be too simple or uniform")
            return FeatureMatchingResult([], [], "orb")

        # Match and filter features
        good_matches = ORBMatcher._match_and_filter_features(des1, des2, distance_threshold)

        log.info(f"Good matches after distance filter: {len(good_matches)}")

        if len(good_matches) < min_matches:
            log.info(f"Not enough good matches ({len(good_matches)} < {min_matches})")
            return FeatureMatchingResult([], [], "orb")

        # Extract matched keypoint coordinates
        src_pts = np.array([kp1[m.queryIdx].pt for m in good_matches])
        dst_pts = np.array([kp2[m.trainIdx].pt for m in good_matches])

        # Find multiple instances using clustering
        found = ORBMatcher._find_multiple_instances(
            src_pts, dst_pts, good_matches, icon_gray.shape, min_matches, max_matches, screenshot_shape
        )

        log.info(f"ORB found {len(found)} valid matches")
        return FeatureMatchingResult(
            [center for center, _, _ in found],
            [similarity for _, similarity, _ in found],
            "orb",
            scales=[scale for _, _, scale in found],
        )

    @staticmethod
    def _create_orb_detector(icon_img: np.ndarray) -> cv2.ORB:
        """Create ORB detector with adaptive parameters for small icons.

        Small icons (<100px) use reduced pyramid levels and edge threshold
        to prevent over-downsampling and preserve central features.
        """
        # Adaptive parameters based on icon size
        icon_h, icon_w = icon_img.shape[:2]
        icon_size = min(icon_h, icon_w)

        if icon_size < CVConstants.SVG_SMALL_ICON_THRESHOLD:
            # Small icon: reduce pyramid levels, relax edge threshold
            nlevels = CVConstants.ORB_SMALL_ICON_NLEVELS
            edgeThreshold = CVConstants.ORB_SMALL_ICON_EDGE_THRESHOLD
            log.info(f"Small icon ({icon_size}px), using nlevels={nlevels}, edgeThreshold={edgeThreshold}")
        else:
            # Large icon/screenshot: use default parameters
            nlevels = CVConstants.ORB_LEVELS
            edgeThreshold = CVConstants.ORB_EDGE_THRESHOLD

        return cv2.ORB_create(
            nfeatures=CVConstants.ORB_FEATURES,
            scaleFactor=CVConstants.ORB_SCALE_FACTOR,
            nlevels=nlevels,
            edgeThreshold=edgeThreshold,
            patchSize=CVConstants.ORB_PATCH_SIZE,
        )

    @staticmethod
    def _match_and_filter_features(des1: np.ndarray, des2: np.ndarray, distance_threshold: float) -> list:
        """Match features and filter by distance threshold."""
        matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
        matches = matcher.match(des1, des2)

        # Filter and sort matches
        good_matches = [m for m in matches if m.distance <= distance_threshold]
        return sorted(good_matches, key=lambda x: x.distance)

    @staticmethod
    def _find_multiple_instances(
        src_pts: np.ndarray,
        dst_pts: np.ndarray,
        good_matches: list,
        icon_shape: tuple[int, int],
        min_matches: int,
        max_matches: int,
        screenshot_shape: tuple[int, int],
    ) -> list[tuple[tuple[int, int], float, float]]:
        """Find multiple icon instances using clustering: (center, similarity, scale), best first."""
        try:
            # Determine clustering strategy
            if len(dst_pts) <= CVConstants.SMALL_CLUSTER_SIZE:
                log.info("Few matches found, skipping clustering - treating as single icon")
                labels = np.zeros(len(dst_pts))
            else:
                clustering = DBSCAN(eps=CVConstants.ORB_CLUSTERING_EPS, min_samples=min_matches).fit(dst_pts)
                labels = clustering.labels_

            unique_labels = set(labels)
            if -1 in unique_labels:
                unique_labels.remove(-1)  # Remove noise cluster

            log.info(f"Found {len(unique_labels)} potential clusters")

            valid_matches = []

            for label in unique_labels:
                cluster_mask = labels == label
                cluster_src = src_pts[cluster_mask]
                cluster_dst = dst_pts[cluster_mask]
                cluster_matches = [good_matches[i] for i, mask in enumerate(cluster_mask) if mask]

                match = ORBMatcher._process_cluster(
                    cluster_src, cluster_dst, cluster_matches, icon_shape, screenshot_shape
                )

                if match is not None:
                    valid_matches.append(match)

            # Sort by similarity and limit results
            return sorted(valid_matches, key=lambda match: match[1], reverse=True)[:max_matches]

        except (ValueError, AttributeError, IndexError) as e:
            log.error(f"ORB clustering failed: {e}")
            return []
        except Exception as e:
            log.error(f"Unexpected ORB clustering error: {e}", exc_info=True)
            return []

    @staticmethod
    def _process_cluster(
        cluster_src: np.ndarray,
        cluster_dst: np.ndarray,
        cluster_matches: list,
        icon_shape: tuple[int, int],
        screenshot_shape: tuple[int, int],
    ) -> tuple[tuple[int, int], float, float] | None:
        """Process a single cluster to find icon center, similarity and scale."""
        if len(cluster_src) >= CVConstants.MIN_HOMOGRAPHY_POINTS:
            # Use homography for larger clusters
            found = HomographyCalculator.locate_icon(
                cluster_src.reshape(-1, 1, 2),
                cluster_dst.reshape(-1, 1, 2),
                icon_shape,
                CVConstants.ORB_HOMOGRAPHY_THRESHOLD,
                screenshot_shape,
            )

            if found is not None:
                center, scale = found
                avg_distance = float(np.mean([m.distance for m in cluster_matches]))
                similarity = max(0.0, 1.0 - (avg_distance / CVConstants.ORB_MAX_DISTANCE_NORMALIZE))
                log.info(
                    f"ORB cluster match at {center} with {len(cluster_src)} features, similarity: {similarity:.3f}"
                )
                return center, similarity, scale

        elif len(cluster_src) >= 2:
            # Use centroid for small clusters
            center = HomographyCalculator.calculate_centroid(cluster_dst)

            # Validate centroid is within bounds
            screenshot_h, screenshot_w = screenshot_shape
            if not (0 <= center[0] < screenshot_w and 0 <= center[1] < screenshot_h):
                log.warning(f"Rejecting centroid at {center} - outside bounds (0-{screenshot_w}, 0-{screenshot_h})")
                return None

            avg_distance = float(np.mean([m.distance for m in cluster_matches]))
            similarity = max(0.0, 1.0 - (avg_distance / CVConstants.ORB_MAX_DISTANCE_NORMALIZE))
            log.info(f"ORB centroid match at {center} with {len(cluster_src)} features, similarity: {similarity:.3f}")
            return center, similarity, 1.0

        return None


def _similarity_map(screenshot: np.ndarray, icon: np.ndarray, mask: np.ndarray | None) -> np.ndarray:
    """Similarity of *icon* at every position of *screenshot*, comparing only the pixels where *mask* is not 0."""
    if mask is None and (icon == icon[0, 0]).all():
        # OpenCV calls a single-colored icon a perfect match everywhere (millions of matches);
        # with a mask, the matchers skip such icons themselves
        return np.full((1, 1), -np.inf, np.float32)
    result = cv2.matchTemplate(screenshot, icon, cv2.TM_CCOEFF_NORMED, mask=mask)
    if mask is not None:
        # Masked matching gives inf/nan where the screen is uniform. Nearly every screenshot has
        # such places; they are no match and say nothing about the rest of the screen.
        invalid = ~np.isfinite(result)
        if invalid.any():
            log.info(f"{np.count_nonzero(invalid)}/{result.size} positions on uniform background ignored")
            result[invalid] = -np.inf
    return result


def _resize_masked(icon_gray: np.ndarray, mask: np.ndarray, size: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
    """Icon and binary mask at *size*. The color stored in transparent pixels does not mix into the opaque ones."""
    opaque = (mask > 0).astype(np.float32)
    share = cv2.resize(opaque, size, interpolation=cv2.INTER_LINEAR)
    colors = cv2.resize(icon_gray * opaque, size, interpolation=cv2.INTER_LINEAR)
    resized_icon = np.rint(colors / np.maximum(share, 1e-6)).clip(0, 255).astype(np.uint8)
    return resized_icon, np.where(share >= 0.5, np.uint8(255), np.uint8(0))


class TemplateMatcher:
    """Template matching for icon detection."""

    @staticmethod
    def find_icon_locations(
        screenshot_bytes: bytes,
        icon_bytes: bytes,
        threshold: float = CVConstants.DEFAULT_TEMPLATE_THRESHOLD,
        icon_mask: np.ndarray | None = None,
    ) -> FeatureMatchingResult:
        """Find best icon location using template matching.

        Args:
            screenshot_bytes: Screenshot image bytes
            icon_bytes: Icon image bytes
            threshold: Similarity threshold (0.0-1.0)
            icon_mask: Optional mask (255=include, 0=ignore transparent pixels)

        Returns only the single best match (highest similarity) above threshold.
        """
        log.info(f"Template matching starting with threshold={threshold}")

        # Decode images
        decoded = ImageDecoder.decode_images(screenshot_bytes, icon_bytes)
        if decoded is None:
            return FeatureMatchingResult([], [], "template")

        screenshot_img, icon_img = decoded

        # Get dimensions
        icon_h, icon_w = icon_img.shape[:2]
        screenshot_h, screenshot_w = screenshot_img.shape[:2]

        log.info(f"Template matching - Screenshot: {screenshot_w}x{screenshot_h}, Icon: {icon_w}x{icon_h}")

        # Validate mask quality if present (prevents inf/nan from edge cases)
        if icon_mask is not None:
            # Check minimum opaque pixel count
            opaque_count = np.sum(icon_mask > 0)
            if opaque_count < CVConstants.MULTISCALE_TEMPLATE_MIN_MASK_OPAQUE_PIXELS_ABSOLUTE:
                log.warning(
                    f"Template matching skipped - mask too sparse "
                    f"({opaque_count} opaque pixels < {CVConstants.MULTISCALE_TEMPLATE_MIN_MASK_OPAQUE_PIXELS_ABSOLUTE})"
                )
                return FeatureMatchingResult([], [], "template")

            # Check variance in opaque region
            icon_gray = cv2.cvtColor(icon_img, cv2.COLOR_BGR2GRAY)
            opaque_region = icon_gray[icon_mask > 0]
            if len(opaque_region) > 0:
                variance = np.var(opaque_region.astype(np.float32))
                std_dev = np.sqrt(variance)

                if std_dev < CVConstants.MULTISCALE_TEMPLATE_MIN_STD_DEV:
                    log.warning(
                        f"Template matching skipped - masked region too uniform "
                        f"(std_dev: {std_dev:.1f} < {CVConstants.MULTISCALE_TEMPLATE_MIN_STD_DEV})"
                    )
                    return FeatureMatchingResult([], [], "template")

        # Find best match only (highest similarity)
        _, max_val, _, max_loc = cv2.minMaxLoc(_similarity_map(screenshot_img, icon_img, icon_mask))

        log.info(f"Template matching best similarity: {max_val:.3f} at {max_loc}")

        # Return best match if above threshold
        if max_val >= threshold:
            # Validate that icon fits within bounds
            x, y = max_loc
            if x >= 0 and y >= 0 and x + icon_w <= screenshot_w and y + icon_h <= screenshot_h:
                # Convert to center coordinates (convert to Python int for JSON serialization)
                center_x = int(x + icon_w // 2)
                center_y = int(y + icon_h // 2)

                if icon_mask is not None:
                    log.info(f"Template matching used mask (ignored {np.sum(icon_mask == 0)} transparent pixels)")

                log.info(
                    f"Template matching found best match at ({center_x}, {center_y}) with similarity {max_val:.3f}"
                )
                return FeatureMatchingResult(
                    [(center_x, center_y)], [float(max_val)], "template", scales=[1.0], sizes=[(icon_w, icon_h)]
                )
            log.warning(f"Best match at ({x}, {y}) would extend outside bounds, no match")
            return FeatureMatchingResult([], [], "template")
        log.info(f"Best similarity {max_val:.3f} below threshold {threshold}, no match")
        return FeatureMatchingResult([], [], "template")


class CannyEdgeMatcher:
    """Canny edge-based multi-scale template matching for lighting-invariant detection.

    This matcher converts both the screenshot and icon to edge maps using Canny edge
    detection, then performs multi-scale template matching. This approach is robust to:
    - Lighting variations (different brightness, tint, gradients)
    - Color theme changes (light/dark mode)
    - Background color interference

    The edge-based approach focuses on structural outline rather than pixel intensities,
    making it ideal for UI icons that may appear in different color schemes.
    """

    _debug_output_dir: str | Path | None = None  # Class variable for debug output directory

    @classmethod
    def set_debug_output_dir(cls, output_dir: str | Path) -> None:
        """Set directory for saving debug images."""
        cls._debug_output_dir = output_dir

    @staticmethod
    def find_icon_locations(
        screenshot_bytes: bytes,
        icon_bytes: bytes,
        threshold: float = CVConstants.CANNY_EDGE_THRESHOLD,
        fallback_threshold: float = CVConstants.CANNY_EDGE_FALLBACK_THRESHOLD,
        scale_range: tuple = CVConstants.CANNY_EDGE_SCALE_RANGE,
        scale_step_fine: float = CVConstants.CANNY_EDGE_SCALE_STEP_FINE,
        scale_step_coarse: float = CVConstants.CANNY_EDGE_SCALE_STEP_COARSE,
        min_icon_size: int = CVConstants.CANNY_EDGE_MIN_ICON_SIZE,
    ) -> FeatureMatchingResult:
        """Find icon locations using Canny edge detection + multi-scale template matching.

        Args:
            screenshot_bytes: Screenshot image bytes
            icon_bytes: Icon image bytes
            threshold: Similarity threshold for exact matches (default: 0.85)
            fallback_threshold: Similarity threshold to skip remaining stages (default: 0.75)
            scale_range: (min_scale, max_scale) tuple for multi-scale search (default: 0.1-10.0x)
            scale_step_fine: Scale increment below 1.0x (default: 0.1)
            scale_step_coarse: Scale increment above 1.0x (default: 0.5)
            min_icon_size: Minimum icon size in pixels (default: 15x15)

        Returns:
            FeatureMatchingResult with locations, similarities, and method name
        """
        try:
            # Decode images (no need for alpha channel - edges don't use masks)
            decoded = ImageDecoder.decode_images(screenshot_bytes, icon_bytes)
            if decoded is None:
                log.warning("Canny edge matching - failed to decode images")
                return FeatureMatchingResult([], [], "canny_edge")

            screenshot_img, icon_img = decoded

            # Convert to grayscale
            screenshot_gray = cv2.cvtColor(screenshot_img, cv2.COLOR_BGR2GRAY)
            icon_gray = cv2.cvtColor(icon_img, cv2.COLOR_BGR2GRAY)

            # Preprocess: Gaussian blur to reduce noise
            screenshot_blurred = cv2.GaussianBlur(screenshot_gray, CVConstants.CANNY_EDGE_BLUR_KERNEL, 0)
            icon_blurred = cv2.GaussianBlur(icon_gray, CVConstants.CANNY_EDGE_BLUR_KERNEL, 0)

            # Apply Canny edge detection with auto-thresholding
            screenshot_edges = CannyEdgeMatcher._apply_canny_auto(screenshot_blurred)
            icon_edges = CannyEdgeMatcher._apply_canny_auto(icon_blurred)

            # Optional: dilate edges for more robust matching
            if CVConstants.CANNY_EDGE_DILATE_ITERATIONS > 0:
                kernel = np.ones((3, 3), np.uint8)
                screenshot_edges = cv2.dilate(
                    screenshot_edges, kernel, iterations=CVConstants.CANNY_EDGE_DILATE_ITERATIONS
                )
                icon_edges = cv2.dilate(icon_edges, kernel, iterations=CVConstants.CANNY_EDGE_DILATE_ITERATIONS)

            # Get dimensions
            screenshot_h, screenshot_w = screenshot_edges.shape
            icon_h, icon_w = icon_edges.shape

            log.info(f"Canny edge detection - Screenshot: {screenshot_w}x{screenshot_h}, Icon: {icon_w}x{icon_h}")

            # Check if icon edges are too sparse (not enough structure for matching)
            icon_edge_density = np.sum(icon_edges > 0) / (icon_w * icon_h)
            if icon_edge_density < 0.05:  # Less than 5% edge pixels
                log.info(
                    f"Canny edge matching skipped - icon edges too sparse (density: {icon_edge_density:.3f} < 0.05)"
                )
                return FeatureMatchingResult([], [], "canny_edge")

            # Generate scale list (fine steps below 1.0x, coarse steps above)
            min_scale, max_scale = scale_range
            scales = []

            # Fine steps below 1.0x
            current_scale = min_scale
            while current_scale < 1.0:
                scales.append(current_scale)
                current_scale += scale_step_fine

            # Always test 1.0x
            scales.append(1.0)

            # Coarse steps above 1.0x
            current_scale = 1.0 + scale_step_coarse
            while current_scale <= max_scale:
                scales.append(current_scale)
                current_scale += scale_step_coarse

            # Adding up the steps gives 0.7999... and 0.9999..., for which the icon would be cut
            # one pixel too small; the latter is 1.0, which is in the list anyway
            scales = sorted({round(scale, 2) for scale in scales})

            log.info(
                f"Canny edge multi-scale matching - testing {len(scales)} scales "
                f"from {min_scale}x to {max_scale}x (fine: {scale_step_fine}, coarse: {scale_step_coarse})"
            )

            def match_scale(scale: float) -> ScalePeaks | None:
                size = scaled_size(icon_edges.shape, scale, screenshot_edges.shape, min_icon_size)
                if size is None:
                    return None
                resized_icon_edges = cv2.resize(icon_edges, size, interpolation=cv2.INTER_LINEAR)
                # Re-threshold to ensure binary edge map after resize
                _, resized_icon_edges = cv2.threshold(resized_icon_edges, 128, 255, cv2.THRESH_BINARY)
                result = cv2.matchTemplate(screenshot_edges, resized_icon_edges, cv2.TM_CCOEFF_NORMED)
                return ScalePeaks.of(result, fallback_threshold, scale, size)

            matches, exact_scale = search_scales(match_scale, scales, "Canny edge")
            found = best_matches(matches, "canny_edge", "Stage 0 (Canny edge)", threshold, fallback_threshold)

            if found.success and CannyEdgeMatcher._debug_output_dir:
                save_canny_debug_images(
                    CannyEdgeMatcher._debug_output_dir,
                    screenshot_edges=screenshot_edges,
                    icon_edges=icon_edges,
                    found=found,
                    screenshot_bgr=screenshot_img,
                    icon_bgr=icon_img,
                    best_scale=exact_scale or max(matches, key=lambda m: m.similarity).scale,
                    early_termination=exact_scale is not None,
                )
            return found

        except Exception as e:
            log.warning(f"Canny edge matching failed with error: {str(e)}")
            return FeatureMatchingResult([], [], "canny_edge")

    @staticmethod
    def _apply_canny_auto(image_gray: np.ndarray) -> np.ndarray:
        """Apply Canny edge detection with automatic threshold selection.

        Uses median-based auto-thresholding:
        - Lower threshold: median * 0.66
        - Upper threshold: median * 1.33

        This adapts to different image contrast levels.

        Args:
            image_gray: Grayscale image (already blurred)

        Returns:
            Binary edge map (255 = edge, 0 = non-edge)
        """
        # Calculate median for auto-thresholding
        median = np.median(image_gray)

        # Calculate thresholds
        lower = int(max(0, median * CVConstants.CANNY_EDGE_AUTO_THRESHOLD_LOWER))
        upper = int(min(255, median * CVConstants.CANNY_EDGE_AUTO_THRESHOLD_UPPER))

        # Apply Canny edge detection
        edges = cv2.Canny(image_gray, lower, upper)

        return edges


class MultiScaleTemplateMatcher:
    """Multi-scale template matching for precision-first detection.

    Stage 1 of the staged detection pipeline. Catches exact pixel matches at
    different scales before ORB can match text edges on cluttered screens.
    """

    @staticmethod
    def find_icon_locations(
        screenshot_bytes: bytes,
        icon_bytes: bytes,
        threshold: float = CVConstants.MULTISCALE_TEMPLATE_THRESHOLD,
        fallback_threshold: float = CVConstants.MULTISCALE_TEMPLATE_FALLBACK_THRESHOLD,
        scale_range: tuple = CVConstants.MULTISCALE_TEMPLATE_SCALE_RANGE,
        scale_step_fine: float = CVConstants.MULTISCALE_TEMPLATE_SCALE_STEP_FINE,
        scale_step_coarse: float = CVConstants.MULTISCALE_TEMPLATE_SCALE_STEP_COARSE,
        min_icon_size: int = CVConstants.MULTISCALE_TEMPLATE_MIN_ICON_SIZE,
        icon_mask: np.ndarray | None = None,
    ) -> FeatureMatchingResult:
        """Multi-scale template matching in grayscale with extended scale range.

        Args:
            screenshot_bytes: Screenshot image as bytes
            icon_bytes: Icon image as bytes
            threshold: High precision threshold for exact matches (default: 0.9)
            fallback_threshold: Fallback threshold to skip ORB/SIFT (default: 0.8)
            scale_range: Scale multipliers (default: 0.1x to 10x for extreme scale detection)
            scale_step_fine: Scale increment below 1.0x (default: 0.1 = 10% steps)
            scale_step_coarse: Scale increment above 1.0x (default: 0.5 = 50% steps)
            min_icon_size: Minimum scaled icon size in pixels (default: 10x10)

        Returns:
            FeatureMatchingResult with best match if >= fallback_threshold

        Behavior:
            - Tests all scales (early terminate if > 0.95)
            - Returns success if best_similarity >= fallback_threshold
            - Distinguishes "exact match" (>= threshold) vs "good match" (>= fallback_threshold)

        Performance:
            ~20ms per scale iteration
            Fine scales (0.1-1.0): 10 iterations = ~200ms
            Coarse scales (1.0-10.0): 19 iterations = ~380ms
            Total: ~560ms for 28 scales (vs ~100ms for 5 scales in legacy range)

        Note:
            Scales producing icons smaller than min_icon_size are automatically skipped.
            Use narrower scale_range (e.g., 0.8-1.2) for faster DPI-only detection.
        """
        log.info(
            f"Multi-scale template matching starting with threshold={threshold}, "
            f"fallback_threshold={fallback_threshold}, scale_range={scale_range}, "
            f"scale_step_fine={scale_step_fine}, scale_step_coarse={scale_step_coarse}, "
            f"min_icon_size={min_icon_size}"
        )

        # Decode and convert to grayscale
        decoded = ImageDecoder.decode_images(screenshot_bytes, icon_bytes)
        if decoded is None:
            return FeatureMatchingResult([], [], "multiscale_template")

        screenshot_img, icon_img = decoded
        screenshot_gray = cv2.cvtColor(screenshot_img, cv2.COLOR_BGR2GRAY)
        icon_gray = cv2.cvtColor(icon_img, cv2.COLOR_BGR2GRAY)

        # Generate non-uniform scale progression
        # Part 1: Fine steps for downscaling (0.1 to 1.0, step 0.1)
        scales_below_1 = np.round(np.arange(scale_range[0], 1.0, scale_step_fine), 2)

        # Part 2: Coarse steps for upscaling (1.0 to 10.0, step 0.5)
        scales_above_1 = np.round(np.arange(1.0, scale_range[1] + scale_step_coarse, scale_step_coarse), 2)

        # Combine and deduplicate (remove duplicate 1.0)
        all_scales = np.unique(np.concatenate([scales_below_1, scales_above_1]))

        log.info(
            f"Testing {len(all_scales)} scales (fine: {len(scales_below_1)}, "
            f"coarse: {len(scales_above_1)}, total unique: {len(all_scales)})"
        )
        log.info(f"Scale range: {all_scales[0]:.2f}x to {all_scales[-1]:.2f}x")

        def match_scale(scale: float) -> ScalePeaks | None:
            # The original size is always tested, however small the icon is
            size = scaled_size(icon_gray.shape, scale, screenshot_gray.shape, 0 if scale == 1.0 else min_icon_size)
            if size is None:
                return None
            resized_mask = None
            if icon_mask is None:
                resized_icon = cv2.resize(icon_gray, size, interpolation=cv2.INTER_LINEAR)
            else:
                resized_icon, resized_mask = _resize_masked(icon_gray, icon_mask, size)
                if not MultiScaleTemplateMatcher._is_usable(resized_icon, resized_mask, scale):
                    return None

            result = _similarity_map(screenshot_gray, resized_icon, resized_mask)
            return ScalePeaks.of(result, fallback_threshold, scale, size)

        matches, _ = search_scales(match_scale, all_scales, "Multi-scale template")

        # Log mask usage for debugging (counts refer to original icon, not scaled)
        if icon_mask is not None:
            original_transparent = np.sum(icon_mask == 0)
            original_total = icon_mask.size
            log.info(
                f"Multi-scale matching used mask "
                f"(original icon: {original_transparent}/{original_total} transparent pixels)"
            )

        return best_matches(
            matches, "multiscale_template", "Stage 1 (multi-scale template)", threshold, fallback_threshold
        )

    @staticmethod
    def _is_usable(resized_icon: np.ndarray, mask: np.ndarray, scale: float) -> bool:
        """Whether enough of the icon is left to match at this scale."""
        height, width = resized_icon.shape
        opaque_count = int(np.count_nonzero(mask))
        total_pixels = width * height
        min_opaque_pixels = max(
            CVConstants.MULTISCALE_TEMPLATE_MIN_MASK_OPAQUE_PIXELS_ABSOLUTE,
            int(CVConstants.MULTISCALE_TEMPLATE_MIN_MASK_OPAQUE_RATIO * total_pixels),
        )
        skipped = f"Skipping scale {scale:.2f}x ({width}x{height} pix.)"
        if opaque_count < min_opaque_pixels:
            log.info(f"{skipped} - mask too sparse ({opaque_count}/{total_pixels} opaque, need {min_opaque_pixels})")
            return False

        # A flat region matches everywhere
        std_dev = np.sqrt(np.var(resized_icon[mask > 0].astype(np.float32)))
        if std_dev < CVConstants.MULTISCALE_TEMPLATE_MIN_STD_DEV:
            log.info(
                f"{skipped} - masked region too uniform "
                f"(std_dev: {std_dev:.1f} < {CVConstants.MULTISCALE_TEMPLATE_MIN_STD_DEV})"
            )
            return False

        if opaque_count / total_pixels < CVConstants.MULTISCALE_TEMPLATE_MIN_MASK_OPAQUE_RATIO_DEGENERATE:
            log.info(f"{skipped} - mask nearly empty ({opaque_count / total_pixels * 100:.1f}% opaque)")
            return False
        return True
