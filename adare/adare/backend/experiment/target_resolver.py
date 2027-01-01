"""
Target Resolution Module using existing MCP GUI Server.

This module provides target resolution by leveraging the existing MCP GUI server
for CV/OCR capabilities (find_icon and find_text tools).
"""

import asyncio
import base64
import binascii
import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adare.backend.experiment.cell_target import AmbiguousCellError, find_cell, is_line
from adare.types.playbook import (
    BestConfidenceStrategy,
    BottomLeftStrategy,
    BottomRightStrategy,
    ClosestToStrategy,
    LargestStrategy,
    SmallestStrategy,
    SweepStrategy,
    Target,
    TextMatchConfig,
    TopLeftStrategy,
    TopRightStrategy,
)
from adare.types.targets import Cell, ExactTextStrategy, default_strategy

# Stage events are now handled by action events in playbook controller

log = logging.getLogger(__name__)

# Scores this close are the same: they differ by rounding, which depends on what else is on the screen
EQUAL_CONFIDENCE = 0.001


@dataclass
class TargetMatch:
    """Represents a found target with confidence and location."""

    coordinates: tuple[int, int]
    confidence: float
    method: str  # 'image', 'text', 'position'
    region: tuple[int, int, int, int] | None = None  # x, y, width, height
    text: str | None = None  # Original text for text matches
    size: tuple[int, int] | None = None  # of the matched image on the screen
    equal_to_best: bool = False  # shows the same picture as the best match
    found_by: str | None = None  # search method of the CV server (image matches)
    evidence: dict[str, Any] | None = None  # why this match was selected, for the run's record


class TargetResolutionError(RuntimeError):
    """The screen could not be searched, so nothing is known about the target.

    Not the same as "target not found" (``None``): that is a finding, and makes a
    ``not_exists`` condition true.
    """


class CVServerClient:
    """Calls the tools of one cv-server; any failure is a :class:`TargetResolutionError`."""

    def __init__(self, url: str, timeout: float = 120.0):
        self.url = url
        self.timeout = timeout

    async def call_tool(self, tool: str, params: dict[str, Any]) -> dict[str, Any]:
        """Call ``tool`` and return its result dict."""
        # fastmcp takes about a second to import, which every CLI command would pay
        import httpx
        from fastmcp import Client
        from fastmcp.exceptions import FastMCPError
        from mcp.shared.exceptions import McpError

        try:
            async with Client(self.url, timeout=self.timeout) as client:
                result = await client.call_tool(tool, params)
            data = result.data
            if data is None and result.content:
                data = json.loads(result.content[0].text)
        except (FastMCPError, McpError, httpx.HTTPError, OSError, RuntimeError, ValueError) as e:
            raise TargetResolutionError(f"CV server at {self.url}: {tool} failed: {type(e).__name__}: {e}") from e
        if not isinstance(data, dict):
            raise TargetResolutionError(f"CV server at {self.url}: {tool} returned no result")
        if data.get("error"):
            raise TargetResolutionError(f"CV server at {self.url}: {tool} failed: {data['error']}")
        return data


class MCPTargetResolver:
    """
    Target resolver using existing MCP GUI server for CV/OCR.

    This class connects to your existing mcp_gui.py server to perform
    image recognition and text detection for target resolution.
    """

    def __init__(
        self,
        experiment_dir: Path,
        mcp_gui_url: str = "http://localhost:13109/mcp",
        experiment_run_ulid: str | None = None,
        vm_client=None,
        os_key: str = "windows",
        confidence_floor: float = 0.7,
    ):
        """
        Initialize MCP target resolver.

        Args:
            experiment_dir: Path to experiment directory (contains images/)
            mcp_gui_url: URL of the MCP GUI server
            experiment_run_ulid: ULID for experiment run (for stage logging)
            vm_client: Connected AdareVMClient used to extract icons for
                `target.icon` (None disables icon-library resolution).
            os_key: OS profile / build identifier keying the icon cache.
            confidence_floor: Minimum confidence for a selected match to be
                accepted. Also passed as the `threshold` to find_icon so
                low-confidence CV matches are filtered at the source. Applies
                to all methods; OCR text confidences are typically well above
                this default so text matching is unaffected in practice.
        """
        self.experiment_dir = experiment_dir
        self.images_dir = experiment_dir / "img" if experiment_dir else None
        self.mcp_client = CVServerClient(mcp_gui_url)
        self.experiment_run_ulid = experiment_run_ulid
        self.confidence_floor = confidence_floor
        self._vm_client = vm_client
        self.os_key = os_key
        self._icon_library = None  # lazily constructed IconLibrary
        # Where the last search saw something similar but not the same image; None if it found it, or nothing
        self.last_near_miss: dict[str, Any] | None = None

    def set_vm_client(self, vm_client) -> None:
        """Update the WebSocket client used for icon extraction (reconnect)."""
        self._vm_client = vm_client
        if self._icon_library is not None:
            self._icon_library.vm_client = vm_client

    def _get_icon_library(self):
        """Lazily build the IconLibrary bound to this resolver's VM client."""
        if self._icon_library is None:
            from adare.backend.experiment.icon_library import IconLibrary

            self._icon_library = IconLibrary(os_key=self.os_key, vm_client=self._vm_client)
        return self._icon_library

    def _select_match_by_strategy(
        self, matches: list[TargetMatch], strategy, reference_coords: tuple[int, int] | None = None
    ) -> TargetMatch | None:
        """
        Select a single match from multiple matches based on strategy.

        Args:
            matches: List of found matches
            strategy: Strategy object for selection
            reference_coords: Optional reference coordinates for ClosestToStrategy

        Returns:
            Selected match or None if no valid match
        """
        if not matches:
            return None

        # If only one match, return it directly without applying strategy
        if len(matches) == 1:
            return matches[0]

        if strategy is None:
            raise ValueError(
                f"Found {len(matches)} matches but no strategy was provided to select from them. "
                f"Please specify a strategy (e.g., BestConfidence, TopLeft, etc.) to handle multiple matches."
            )

        # Dispatch to strategy-specific handler
        handler = self._get_strategy_handler(strategy)
        if handler is not None:
            return handler(matches, strategy, reference_coords)

        log.warning(f"Unknown strategy type: {type(strategy)}, using first match")
        return matches[0]

    def _get_strategy_handler(self, strategy):
        """Return the handler method for the given strategy, or None if unknown."""
        dispatch = [
            (SweepStrategy, self._select_by_sweep),
            (BestConfidenceStrategy, self._select_by_best_confidence),
            (ClosestToStrategy, self._select_by_closest_to),
            ((TopLeftStrategy, TopRightStrategy, BottomLeftStrategy, BottomRightStrategy), self._select_by_corner),
            (LargestStrategy, self._select_by_largest),
            (SmallestStrategy, self._select_by_smallest),
        ]
        for strategy_type, handler in dispatch:
            if isinstance(strategy, strategy_type):
                return handler
        return None

    @staticmethod
    def _prefer_exact(matches: list[TargetMatch], text: str) -> list[TargetMatch]:
        """The matches whose line is *text* and nothing more, or all if there is none."""
        wanted = text.strip().casefold()
        found = (
            [match for match in matches if (match.text or '').strip().casefold() == wanted]
            or [match for match in matches if is_line(match.text or '', text)]
            or matches
        )
        if len(found) > 1:
            log.warning(f"Text '{text}' is on the screen {len(found)} times, using the top left one")
        return found

    @staticmethod
    def _select_by_sweep(matches, strategy, _reference_coords):
        """Select match by sweep index (spatial reading order)."""
        sorted_matches = sorted(matches, key=lambda m: (m.coordinates[1], m.coordinates[0]))
        index = strategy.index
        if 1 <= index <= len(sorted_matches):
            return sorted_matches[index - 1]
        log.warning(f"Sweep index {index} out of range (1-{len(sorted_matches)}), using first match")
        return sorted_matches[0]

    @staticmethod
    def _select_by_best_confidence(matches, _strategy, _reference_coords):
        """Select match with highest confidence score, the top left one of equal copies."""
        best_confidence = max(m.confidence for m in matches)
        best_matches = MCPTargetResolver._equal_copies(matches)
        if len(best_matches) > 1:
            log.warning(
                f"BestConfidenceStrategy: {len(best_matches)} matches are equally good "
                f"(confidence {best_confidence:.3f}), using the top left one"
            )
        return min(best_matches, key=lambda m: (m.coordinates[1], m.coordinates[0]))

    @staticmethod
    def _equal_copies(matches: list[TargetMatch]) -> list[TargetMatch]:
        """The best match, all that look the same and all with the same score."""
        best_confidence = max(m.confidence for m in matches)
        return [m for m in matches if m.equal_to_best or best_confidence - m.confidence <= EQUAL_CONFIDENCE]

    @staticmethod
    def _select_by_closest_to(matches, strategy, reference_coords):
        """Select match closest to reference point (target reference or coordinate mode)."""
        if strategy.text or strategy.image:
            return MCPTargetResolver._select_closest_to_reference(matches, strategy, reference_coords)
        return MCPTargetResolver._select_closest_to_coords(matches, strategy)

    @staticmethod
    def _select_closest_to_reference(matches, strategy, reference_coords):
        """Select match closest to a resolved reference target."""
        if reference_coords is None:
            if hasattr(strategy, '_resolved_reference_coords'):
                reference_coords = strategy._resolved_reference_coords
            else:
                log.error("ClosestToStrategy: Reference coordinates missing for text/image reference mode")
                return None

        def distance(match):
            x, y = match.coordinates
            ref_x, ref_y = reference_coords
            return ((x - ref_x) ** 2 + (y - ref_y) ** 2) ** 0.5

        if strategy.max_distance:
            matches = [m for m in matches if distance(m) <= strategy.max_distance]
            if not matches:
                log.warning(f"ClosestToStrategy: No matches within max_distance {strategy.max_distance}px")
                return None

        min_dist = min(distance(m) for m in matches)
        closest_matches = [m for m in matches if distance(m) == min_dist]
        if len(closest_matches) > 1:
            log.warning(
                f"ClosestToStrategy: {len(closest_matches)} matches tied at distance {min_dist:.1f}, using first"
            )
        return closest_matches[0]

    @staticmethod
    def _select_closest_to_coords(matches, strategy):
        """Select match closest to explicit (x, y) coordinates."""

        def distance(match):
            x, y = match.coordinates
            return ((x - strategy.x) ** 2 + (y - strategy.y) ** 2) ** 0.5

        if strategy.max_distance:
            nearest = min(matches, key=distance)
            matches = [m for m in matches if distance(m) <= strategy.max_distance]
            if not matches:
                log.warning(
                    f"ClosestToStrategy: No match within {strategy.max_distance}px of ({strategy.x}, {strategy.y}), "
                    f"the nearest is at {nearest.coordinates}"
                )
                return None

        min_dist = min(distance(m) for m in matches)
        closest_matches = [m for m in matches if distance(m) == min_dist]
        if len(closest_matches) > 1:
            log.warning(
                f"ClosestToStrategy: {len(closest_matches)} matches tied at distance {min_dist:.1f}, using first"
            )
        return closest_matches[0]

    @staticmethod
    def _select_by_corner(matches, strategy, _reference_coords):
        """Select match by corner position (TopLeft, TopRight, BottomLeft, BottomRight)."""
        # Determine sort key based on strategy type
        strategy_name = type(strategy).__name__
        y_sign = 1 if isinstance(strategy, (TopLeftStrategy, TopRightStrategy)) else -1
        x_sign = 1 if isinstance(strategy, (TopLeftStrategy, BottomLeftStrategy)) else -1
        sorted_matches = sorted(matches, key=lambda m: (y_sign * m.coordinates[1], x_sign * m.coordinates[0]))
        edge_y = sorted_matches[0].coordinates[1]
        edge_matches = [m for m in sorted_matches if m.coordinates[1] == edge_y]
        if len(edge_matches) > 1:
            edge_label = "top" if y_sign == 1 else "bottom"
            side_label = "leftmost" if x_sign == 1 else "rightmost"
            log.warning(
                f"{strategy_name}: {len(edge_matches)} matches at same {edge_label} row y={edge_y}, using {side_label}"
            )
        return edge_matches[0]

    @staticmethod
    def _select_by_largest(matches, _strategy, _reference_coords):
        """Select match with largest bounding region area."""

        def area(match):
            if match.region:
                return match.region[2] * match.region[3]
            return 0

        max_area = max(area(m) for m in matches)
        largest_matches = [m for m in matches if area(m) == max_area]
        if len(largest_matches) > 1:
            log.warning(f"LargestStrategy: {len(largest_matches)} matches tied with area {max_area}, using first")
        return largest_matches[0]

    @staticmethod
    def _select_by_smallest(matches, _strategy, _reference_coords):
        """Select match with smallest bounding region area."""

        def area(match):
            if match.region:
                return match.region[2] * match.region[3]
            return float('inf')

        min_area = min(area(m) for m in matches)
        smallest_matches = [m for m in matches if area(m) == min_area]
        if len(smallest_matches) > 1:
            log.warning(f"SmallestStrategy: {len(smallest_matches)} matches tied with area {min_area}, using first")
        return smallest_matches[0]

    async def resolve_target(
        self, target: Target, screenshot_base64: str = None, offset_x: int = 0, offset_y: int = 0
    ) -> TargetMatch | None:
        """
        Resolve a playbook target to screen coordinates using MCP GUI server.

        Args:
            target: Target to resolve (image, text, or position)
            screenshot_base64: Base64 encoded screenshot data (required for image/text targets)
            offset_x: X offset for coordinates
            offset_y: Y offset for coordinates

        Returns:
            TargetMatch if found, None if the target is not on the screenshot

        Raises:
            TargetResolutionError: If the screenshot could not be searched
            FileNotFoundError: If the image file of the target does not exist
        """
        self.last_near_miss = None
        reference_coords = None

        # Handle ClosestToStrategy with target reference
        if isinstance(target.strategy, ClosestToStrategy) and (target.strategy.text or target.strategy.image):
            result = await self._resolve_closest_to_reference(target, screenshot_base64, offset_x, offset_y)
            if result is None:
                return None
            reference_coords, screenshot_base64, offset_x, offset_y = result

        # Direct position coordinates
        if target.position:
            return TargetMatch(coordinates=tuple(target.position), confidence=1.0, method='position')

        if not (target.image or target.text or target.icon or target.cell):
            log.warning(f"Target has no valid resolution method: {target}")
            return None
        if not screenshot_base64:
            raise TargetResolutionError("Screenshot data required for image/icon/text/cell targets")

        if target.cell:
            return await self._resolve_cell_target(target.cell, target.label, screenshot_base64, offset_x, offset_y)
        if target.text and not (target.icon or target.image):
            return await self._resolve_text_target(target, screenshot_base64, offset_x, offset_y, reference_coords)
        return await self._resolve_image_target(target, screenshot_base64, offset_x, offset_y, reference_coords)

    async def dump_all_text(self, screenshot_base64: str):
        """Full OCR dump of a screenshot (``get_all_text``), for failure evidence.

        Returns the detections as a JSON-safe list/dict, or None if the CV server could not
        be reached or returned nothing.
        """
        if not screenshot_base64:
            return None
        try:
            data = await self.mcp_client.call_tool(
                "get_all_text",
                {"screenshot_base64": screenshot_base64, "offset_x": 0, "offset_y": 0, "format": "json"},
            )
        except TargetResolutionError as e:
            log.warning(f"OCR dump failed: {e}")
            return None
        return data.get("all_text", data)

    async def find_element(
        self,
        description: str,
        screenshot_base64: str,
        *,
        near: tuple[int, int] | None = None,
        offset_x: int = 0,
        offset_y: int = 0,
    ) -> TargetMatch | None:
        """Ground a natural-language element description to a :class:`TargetMatch`.

        A described-element grounding path parallel to the CV/OCR resolvers:
        instead of matching a pre-cropped image (``find_icon``) or OCR text
        (``find_text``), it asks the LocateAnything sidecar for the element's
        bounding box and returns a match whose ``coordinates`` are the box
        centre and whose ``region`` is ``(left, top, width, height)``. Requires
        ``ADARE_LOCATE_URL`` (the sidecar); returns ``None`` if unset or on miss.

        Unlike ``find_icon``/``find_text`` this uses a model and so is intended
        for authoring/grounding, not for deterministic (no-LLM) replay.
        """
        from adare.config.server import LOCATE_MODE, LOCATE_URL

        if not LOCATE_URL:
            log.warning("find_element requires ADARE_LOCATE_URL (LocateAnything sidecar) to be set")
            return None

        from adare.backend.experiment.grounding import LocateAnythingClient
        from adare.backend.experiment.grounding.locate_anything import LocateAnythingError

        client = LocateAnythingClient(LOCATE_URL, mode=LOCATE_MODE)
        near_f = (float(near[0]), float(near[1])) if near else None
        try:
            det = await asyncio.to_thread(client.best_for, screenshot_base64, description, near=near_f)
        except LocateAnythingError as exc:
            log.error(f"LocateAnything grounding failed for '{description}': {exc}")
            return None

        if det is None:
            log.warning(f"LocateAnything found no element for '{description}'")
            return None

        x1, y1, x2, y2 = det.box
        cx = int(round((x1 + x2) / 2)) + offset_x
        cy = int(round((y1 + y2) / 2)) + offset_y
        region = (int(round(x1)) + offset_x, int(round(y1)) + offset_y, int(round(x2 - x1)), int(round(y2 - y1)))
        log.info(f"LocateAnything grounded '{description}' to {(cx, cy)} region={region}")
        return TargetMatch(
            coordinates=(cx, cy),
            confidence=1.0,
            method='element',
            region=region,
            text=description,
        )

    async def _resolve_closest_to_reference(self, target, screenshot_base64, offset_x, offset_y):
        """Resolve the ClosestToStrategy reference target and optionally crop the screenshot.

        Returns:
            Tuple of (reference_coords, screenshot_base64, offset_x, offset_y) on success,
            None if reference target was not found.
        """
        strategy = target.strategy
        log.info(f"ClosestToStrategy using reference: text='{strategy.text}', image='{strategy.image}'")

        reference_target = Target(text=strategy.text, image=strategy.image, strategy=None)
        reference_match = await self.resolve_target(reference_target, screenshot_base64, offset_x, offset_y)

        if not reference_match:
            ref_desc = strategy.text or strategy.image
            log.error(f"ClosestToStrategy: Reference target '{ref_desc}' not found")
            return None

        reference_coords = reference_match.coordinates
        log.info(f"Reference target found at {reference_coords}")

        if strategy.max_distance:
            screenshot_base64, offset_x, offset_y = await self._crop_screenshot_region(
                screenshot_base64, reference_coords, strategy.max_distance, offset_x, offset_y
            )
            log.debug(f"Cropped screenshot to region around {reference_coords} +/-{strategy.max_distance}px")

        return reference_coords, screenshot_base64, offset_x, offset_y

    async def _resolve_image_target(self, target, screenshot_base64, offset_x, offset_y, reference_coords):
        """Find an image, or an icon-library term (e.g. `windows_explorer`), with the find_icon tool.

        A term is first resolved to a cached PNG that was extracted from the target at runtime.
        """
        if target.icon:
            target_desc = f"icon '{target.icon}'"
            image_path = await self._resolve_icon_path(target.icon)
        else:
            target_desc = f"image '{target.image}'"
            image_path = self.images_dir / target.image
        log.debug(f"Searching {target_desc} with {image_path}")
        icon_base64 = self._read_icon_file(image_path)

        data = await self.mcp_client.call_tool(
            "find_icon",
            {
                "icon_base64": icon_base64,
                "screenshot_base64": screenshot_base64,
                "offset_x": offset_x,
                "offset_y": offset_y,
                "threshold": self.confidence_floor,
            },
        )
        locations = data.get("locations", [])
        if not locations:
            self.last_near_miss = data.get("near_miss")
            log.warning(f"No match for {target_desc}{self.describe_near_miss()}")
            return None

        matches = self._build_image_matches(
            locations, data.get("similarities", []), data.get("sizes"), icon_base64, target
        )
        for match, found_by in zip(matches, data.get("methods") or [], strict=False):
            match.found_by = found_by
        for i in data.get("equal_to_best") or []:
            matches[i].equal_to_best = True

        # Set default strategy if none provided
        if target.strategy is None:
            target.strategy = BestConfidenceStrategy()
            log.info(f"No strategy specified for {target_desc}, using default BestConfidenceStrategy")

        selected = self._apply_strategy_and_select(
            matches, target, reference_coords, target_desc, image_candidates=True
        )
        if selected and selected.evidence:
            copies = len(self._equal_copies([m for m in matches if m.confidence >= self.confidence_floor]))
            if copies > 1 and isinstance(target.strategy, BestConfidenceStrategy):
                selected.evidence["equal_copies"] = copies
            selected.evidence["image_sha256"] = hashlib.sha256(base64.b64decode(icon_base64)).hexdigest()
        return selected

    def describe_near_miss(self) -> str:
        """Where something similar is shown, for the message that nothing was found."""
        near_miss = self.last_near_miss
        if not near_miss:
            return ""
        x, y = near_miss["location"]
        return (
            f". Most similar: {near_miss['similarity']:.0%} at ({x}, {y}). "
            "If that is the icon, it looks different here: use a new crop from this screenshot"
        )

    async def _resolve_icon_path(self, term: str) -> Path:
        """Path of the cached PNG of an icon-library term (extracted from the target on first use)."""
        from adare.backend.experiment.icon_library import IconLibraryError

        try:
            return await self._get_icon_library().resolve(term)
        except IconLibraryError as exc:
            raise TargetResolutionError(f"Icon term '{term}' could not be resolved: {exc}") from exc

    @staticmethod
    def _template_native_size(icon_base64: str) -> tuple[int, int] | None:
        """Pixel size (width, height) of a base64-encoded template image, or None if unreadable."""
        try:
            import io

            from PIL import Image

            with Image.open(io.BytesIO(base64.b64decode(icon_base64))) as img:
                return int(img.size[0]), int(img.size[1])
        except (ImportError, OSError, ValueError, binascii.Error):
            return None

    def _build_image_matches(self, locations, similarities, sizes, icon_base64, target) -> list[TargetMatch]:
        """Build TargetMatch objects for image/icon candidates.

        ``locations`` are match centres. A ``region`` is attached only when the target
        has an offset whose ``base`` is not ``center``: the base then anchors on the
        matched box (same as for text targets). For ``center`` (the default) no region
        is set, so existing playbooks resolve to exactly the same pixel as before.
        The box size is the one reported by the CV server (``sizes``) or, for a server
        that does not report it, the template's native size.
        """
        need_region = bool(target.offset) and target.offset.base != 'center'
        native = self._template_native_size(icon_base64) if need_region else None

        matches = []
        for i, (x, y) in enumerate(locations):
            confidence = similarities[i] if i < len(similarities) else 0.8
            match = TargetMatch(coordinates=(x, y), confidence=confidence, method='image')
            if sizes and i < len(sizes) and sizes[i]:
                match.size = (int(sizes[i][0]), int(sizes[i][1]))
            if need_region:
                size = match.size or native
                if size and size[0] > 0 and size[1] > 0:
                    w, h = size
                    match.region = (int(x) - w // 2, int(y) - h // 2, w, h)
                else:
                    log.warning(
                        f"Offset base '{target.offset.base}' requested but the match size is unknown; using centre"
                    )
            matches.append(match)
        return matches

    def _read_icon_file(self, image_path: Path) -> str:
        """Read and base64-encode an icon file."""
        try:
            with open(image_path, "rb") as f:
                icon_bytes = f.read()
            icon_base64 = base64.b64encode(icon_bytes).decode('utf-8')
            log.debug(f"Encoded icon to base64, size: {len(icon_base64)} chars")
            return icon_base64
        except FileNotFoundError:
            log.error(f"Icon file not found: {image_path}")
            raise
        except OSError as e:
            raise TargetResolutionError(f"Failed to read icon file {image_path}: {e}") from e

    async def _resolve_text_target(self, target, screenshot_base64, offset_x, offset_y, reference_coords):
        """Resolve a text-based target using MCP find_text."""
        log.debug(f"Using MCP find_text for text: {target.text}")

        text_match = target.text_match or TextMatchConfig()
        mcp_params = self._build_text_mcp_params(target, screenshot_base64, offset_x, offset_y, text_match)

        log.debug(f"Text matching mode: {text_match.mode}")

        locations_data = await self.mcp_client.call_tool("find_text", mcp_params)
        locations = locations_data.get("locations", [])
        confidences = locations_data.get("confidences", [])

        if not locations:
            log.warning(f"Text '{target.text}' not found via MCP")
            return None

        matches = self._build_text_matches(locations, confidences)

        # Set default strategy if none provided
        if target.strategy is None:
            target.strategy = default_strategy(target)
        if isinstance(target.strategy, ExactTextStrategy):
            matches = self._prefer_exact(matches, target.text)

        target_desc = f"text '{target.text}'"
        return self._apply_strategy_and_select(matches, target, reference_coords, target_desc)

    async def _resolve_cell_target(
        self, cell: Cell, label: str, screenshot_base64: str, offset_x: int, offset_y: int
    ) -> TargetMatch | None:
        """Find the place where the row and the column of *cell* cross."""
        data = await self.mcp_client.call_tool("get_all_text", {"screenshot_base64": screenshot_base64})
        texts = data.get("all_text", [])
        try:
            found = await asyncio.to_thread(find_cell, base64.b64decode(screenshot_base64), texts, cell)
        except AmbiguousCellError as exc:
            raise TargetResolutionError(f"{label}: {exc}") from exc
        if found is None:
            log.warning(f"No {label} on the screen")
            return None
        x, y = found.center[0] + offset_x, found.center[1] + offset_y
        match = TargetMatch(coordinates=(x, y), confidence=1.0, method='cell', text=label)
        match.found_by = 'grid' if found.box else 'texts'
        if found.box:
            left, top, right, bottom = found.box
            match.region = (left + offset_x, top + offset_y, right - left, bottom - top)
        log.info(f"Found {label} at {match.coordinates} by its {match.found_by}")
        return match

    @staticmethod
    def _build_text_mcp_params(target, screenshot_base64, offset_x, offset_y, text_match):
        """Build the MCP call parameters for find_text."""
        mcp_params = {
            "text": target.text,
            "screenshot_base64": screenshot_base64,
            "offset_x": offset_x,
            "offset_y": offset_y,
            "match_mode": text_match.mode,
        }
        if text_match.flags:
            mcp_params["regex_flags"] = text_match.flags
        if text_match.allow_missing_chars is not None:
            mcp_params["allow_missing_chars"] = text_match.allow_missing_chars
        if text_match.max_missing is not None:
            mcp_params["max_missing"] = text_match.max_missing
        if text_match.min_similarity is not None:
            mcp_params["min_similarity"] = text_match.min_similarity
        if text_match.case_sensitive:
            mcp_params["case_sensitive"] = text_match.case_sensitive
        return mcp_params

    @staticmethod
    def _build_text_matches(locations, confidences):
        """Build TargetMatch list from text location results."""
        matches = []
        for i, location_info in enumerate(locations):
            x = location_info["location"]["x"]
            y = location_info["location"]["y"]
            found_text = location_info["text"]
            confidence = confidences[i] if i < len(confidences) else 0.8
            match = TargetMatch(coordinates=(x, y), confidence=confidence, method='text', text=found_text)

            loc = location_info["location"]
            if "width" in loc and "height" in loc:
                w, h = loc["width"], loc["height"]
                log.info(f"DEBUG: location_info['location'] keys: {loc.keys()}")
                rx = int(x - w / 2)
                ry = int(y - h / 2)
                match.region = (rx, ry, w, h)
                log.info(f"DEBUG: Calculated Region: {match.region} from x={x}, y={y}, w={w}, h={h}")

            matches.append(match)
        return matches

    def _apply_strategy_and_select(self, matches, target, reference_coords, target_desc, image_candidates=False):
        """Log matches, apply strategy, and return the selected match or None.

        For image/icon candidates (``image_candidates=True``) the CV matcher returns many
        weak locations, so candidates below the confidence floor are dropped *before* the
        strategy runs (a weak candidate must not win a spatial strategy and then fail the
        floor check, nor count as the runner-up). If ``target.min_margin`` is set, the
        selected match is accepted only when its confidence beats the best other
        above-floor candidate by at least that margin.
        """
        all_candidates = matches
        if image_candidates:
            matches = [m for m in all_candidates if m.confidence >= self.confidence_floor]
            if len(matches) < len(all_candidates):
                log.info(
                    f"Dropped {len(all_candidates) - len(matches)} of {len(all_candidates)} candidates for "
                    f"{target_desc} below floor {self.confidence_floor:.3f}"
                )
            if not matches:
                log.error(f"Rejected {target_desc}: no candidate at or above floor {self.confidence_floor:.3f}")
                return None

        # Log all found matches
        log.info(f"Found {len(matches)} matches for {target_desc}:")
        for i, match in enumerate(matches):
            if match.text:
                log.info(f"  Match {i + 1}: '{match.text}' at {match.coordinates} (confidence: {match.confidence:.3f})")
            else:
                log.info(f"  Match {i + 1}: at {match.coordinates} (confidence: {match.confidence:.3f})")

        # Log strategy info
        self._log_strategy_info(target.strategy, len(matches))

        try:
            selected_match = self._select_match_by_strategy(matches, target.strategy, reference_coords)
            if selected_match:
                # Fail loudly if the selected match is below the confidence floor:
                # low-confidence CV matches are a common false-positive source.
                if selected_match.confidence < self.confidence_floor:
                    log.error(
                        f"Rejected {target_desc}: selected match confidence "
                        f"{selected_match.confidence:.3f} is below floor {self.confidence_floor:.3f}"
                    )
                    return None
                margin = getattr(target, 'min_margin', None) if image_candidates else None
                if margin is not None:
                    others = [m.confidence for m in matches if m is not selected_match]
                    if others and selected_match.confidence - max(others) < margin:
                        log.error(
                            f"Rejected {target_desc}: selected confidence {selected_match.confidence:.3f} does not "
                            f"beat the runner-up {max(others):.3f} by min_margin {margin:.3f}"
                        )
                        return None
                selected_match.evidence = self._evidence(selected_match, matches)
                selected_index = matches.index(selected_match) + 1
                if selected_match.text:
                    log.info(
                        f"Selected match {selected_index}: '{selected_match.text}' at {selected_match.coordinates} via MCP"
                    )
                else:
                    log.info(f"Selected match {selected_index}: {target_desc} at {selected_match.coordinates} via MCP")
                return selected_match
            log.error(f"Strategy selection returned None for {target_desc} with {len(matches)} matches")
            return None
        except ValueError as strategy_error:
            log.error(f"Strategy selection failed for {target_desc}: {strategy_error}")
            log.error(f"Target strategy: {target.strategy}, Matches: {len(matches)}")
            return None

    @staticmethod
    def _evidence(selected: TargetMatch, matches: list[TargetMatch]) -> dict[str, Any]:
        """What the run records about a match, so that a click can be judged later."""
        others = [match.confidence for match in matches if match is not selected]
        evidence = {
            "similarity": round(float(selected.confidence), 4),
            "found_by": selected.found_by,
            "text": selected.text,
            "size": list(selected.size) if selected.size else None,
            "candidates": len(matches),
            "runner_up": round(float(max(others)), 4) if others else None,
        }
        return {key: value for key, value in evidence.items() if value is not None}

    @staticmethod
    def _log_strategy_info(strategy, match_count):
        """Log strategy name and parameters."""
        strategy_name = strategy.__class__.__name__ if strategy else "default"
        strategy_params = ""
        if strategy and hasattr(strategy, '__dict__'):
            import attrs

            if attrs.has(strategy):
                params = attrs.asdict(strategy)
                if params:
                    strategy_params = f" with params {params}"
        log.info(f"Applying {strategy_name} strategy{strategy_params} to select from {match_count} matches")

    async def _crop_screenshot_region(
        self, screenshot_base64: str, center_coords: tuple[int, int], padding: int, offset_x: int = 0, offset_y: int = 0
    ) -> tuple[str, int, int]:
        """Crop screenshot to region around reference coordinates for optimization.

        Args:
            screenshot_base64: Full screenshot (base64)
            center_coords: Center point (x, y)
            padding: Distance in pixels to extend from center
            offset_x: Current X offset
            offset_y: Current Y offset

        Returns:
            Tuple of (cropped_screenshot_base64, new_offset_x, new_offset_y)
        """
        import base64

        import cv2
        import numpy as np

        try:
            # Decode screenshot
            img_bytes = base64.b64decode(screenshot_base64)
            img_array = np.frombuffer(img_bytes, dtype=np.uint8)
            img = cv2.imdecode(img_array, cv2.IMREAD_COLOR)

            if img is None:
                log.warning("Failed to decode screenshot for cropping, using full screenshot")
                return screenshot_base64, offset_x, offset_y

            h, w = img.shape[:2]
            cx, cy = center_coords

            # Calculate crop region with bounds checking
            x1 = max(0, cx - padding)
            y1 = max(0, cy - padding)
            x2 = min(w, cx + padding)
            y2 = min(h, cy + padding)

            # Crop image
            cropped_img = img[y1:y2, x1:x2]

            # Encode back to base64
            _, buffer = cv2.imencode('.png', cropped_img)
            cropped_base64 = base64.b64encode(buffer).decode('utf-8')

            # Calculate new offsets (coordinates in cropped image need adjustment)
            new_offset_x = offset_x + x1
            new_offset_y = offset_y + y1

            log.debug(f"Cropped region: ({x1},{y1}) to ({x2},{y2}), new offsets: ({new_offset_x},{new_offset_y})")

            return cropped_base64, new_offset_x, new_offset_y

        except (ValueError, TypeError, OSError, cv2.error) as e:
            log.warning(f"Screenshot cropping failed: {e}, using full screenshot")
            return screenshot_base64, offset_x, offset_y


class MCPConditionChecker:
    """
    Helper class for checking playbook conditions using MCP GUI server.

    Used by BlockAction to evaluate 'when' conditions.
    """

    def __init__(self, target_resolver: MCPTargetResolver):
        """
        Initialize condition checker.

        Args:
            target_resolver: MCPTargetResolver instance
        """
        self.resolver = target_resolver

    async def check_conditions(self, conditions: list, screenshot_base64: str = None) -> bool:
        """
        Check if all conditions are met using MCP GUI server.

        Args:
            conditions: List of ExistsCondition/NotExistsCondition objects
            screenshot_base64: Base64 encoded screenshot data

        Returns:
            True if all conditions are met, False otherwise

        Raises:
            TargetResolutionError: If the screenshot could not be searched
        """
        from adare.types.playbook import ExistsCondition, NotExistsCondition

        for condition in conditions:
            if isinstance(condition, ExistsCondition):
                # Check if target exists
                target = Target(image=condition.image, text=condition.text)
                match = await self.resolver.resolve_target(target, screenshot_base64)
                if not match:
                    log.debug("Exists condition failed: target not found")
                    return False

            elif isinstance(condition, NotExistsCondition):
                # Check if target does NOT exist
                target = Target(image=condition.image, text=condition.text)
                match = await self.resolver.resolve_target(target, screenshot_base64)
                if match:
                    log.debug("NotExists condition failed: target found")
                    return False

        log.debug("All conditions met")
        return True
