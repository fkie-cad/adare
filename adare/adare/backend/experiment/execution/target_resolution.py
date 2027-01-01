"""
Target resolution logic for playbook actions.

Handles finding targets on screen using image/text matching and screenshot management.
"""

import base64
import binascii
import csv
import logging
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

import attrs

from adare.backend.events.emitters import emit_action
from adare.backend.experiment.screenshot_store import store_screenshot
from adare.types.step_actions import ExecuteAction, FindAction
from adare.types.targets import default_strategy

from .base import ActionResult, get_target_info, serialize_target

if TYPE_CHECKING:
    from adare.backend.experiment.popups import Popups

log = logging.getLogger(__name__)


class TargetResolutionExecutor:
    """Handles target resolution and screenshot management."""

    def __init__(
        self,
        websocket_client,
        target_resolver,
        experiment_run_id: str | None = None,
        debug_screenshots: bool = False,
        screenshots_dir: Path | None = None,
        gui_executor=None,
    ):
        """
        Initialize target resolution executor.

        Args:
            websocket_client: Connected WebSocket client to adarevm
            target_resolver: Target resolver for image/text targets
            experiment_run_id: Experiment run ID for event emission
            debug_screenshots: Whether to save screenshots for debugging
            screenshots_dir: Directory to save debug screenshots
            gui_executor: GUI executor for mode-aware screenshot operations
        """
        self.client = websocket_client
        self.target_resolver = target_resolver
        self.experiment_run_id = experiment_run_id
        self.debug_screenshots = debug_screenshots
        self.screenshots_dir = screenshots_dir
        self.gui_executor = gui_executor
        self.screenshot_counter = 0
        # Last screenshot a search ran on and the target it looked for (failure evidence, G8).
        self.last_screenshot_base64: str | None = None
        self.last_target = None
        # How the most recent target was found (TargetMatch.evidence), None if it was not
        self.last_evidence: dict | None = None
        # The frame the most recent target coordinates were found on: the effect check's
        # "before" frame (EffectProbe resets it when an action starts).
        self.resolution_frame: str | None = None
        self.current_action_prefix: str | None = None
        self._manifest_initialized = False
        # The playbook's rules for windows that may be in the way (set by ActionExecutor)
        self.popups: Popups | None = None

        # Successful matches by _cache_key(), see cache_match()
        self.last_match_cache = {}

        # Monotonic counter, incremented once per target-resolution attempt (see
        # begin_resolution()). Used to restrict cache reuse to strictly the next
        # target-resolution attempt after the one that populated the cache entry,
        # instead of an unbounded whole-run cache.
        self._resolution_generation = 0

    def begin_resolution(self):
        """Advance the resolution-generation counter. Call once per target-resolution attempt."""
        self._resolution_generation += 1

    @staticmethod
    def _cache_key(target) -> str:
        """Identify a target by all its fields and the parameters of its strategy."""
        return repr(attrs.evolve(target, use_cache=None))

    def cache_match(self, target, match_result, screenshot_path: str = None, frame: str | None = None):
        """
        Cache a successful target match.

        Args:
            target: The Target definition used
            match_result: The result from target_resolver.resolve_target
            screenshot_path: Path to the screenshot where match was found
        """
        if not match_result:
            return

        cache_key = self._cache_key(target)
        self.last_match_cache[cache_key] = {
            'result': match_result,
            'timestamp': time.time(),
            'screenshot_path': screenshot_path,
            'generation': self._resolution_generation,
            'frame': frame,
        }
        log.debug(f"Cached match for target {cache_key} at generation {self._resolution_generation}")

    def get_cached_match(self, target):
        """
        Retrieve a cached match for the target if it was populated by the
        target-resolution attempt immediately preceding the current one. A cache
        entry is only valid for the single next target-resolution attempt after
        the one that produced it - any other generation is treated as a miss and
        the stale entry is dropped so it can never be resurrected by a later,
        coincidental generation match.

        Args:
            target: The Target to look up

        Returns:
            Tuple of (Match object or None, screenshot_path or None, age_seconds or None)
        """
        cache_key = self._cache_key(target)
        if cache_key in self.last_match_cache:
            cache_entry = self.last_match_cache[cache_key]

            if cache_entry['generation'] != self._resolution_generation - 1:
                log.debug(
                    f"Dropping stale cache entry for target {cache_key} "
                    f"(cached at generation {cache_entry['generation']}, now at {self._resolution_generation})"
                )
                del self.last_match_cache[cache_key]
                return None, None, None

            age = time.time() - cache_entry['timestamp']

            # Log debug info but don't commit to using it yet
            log.debug(f"Cache hit for target {cache_key} (age: {age:.2f}s)")
            return cache_entry['result'], cache_entry['screenshot_path'], age

        return None, None, None

    async def resolve_target_with_steps(
        self, target, parent_action_id: str = None, event_emitter=None, action_context: str = None
    ) -> tuple[int, int] | None:
        """Resolve the target; if it is not there, close known pop-ups and search again."""
        while True:
            coords = await self._search_target(target, parent_action_id, event_emitter, action_context)
            if coords or not self.popups or not await self.popups.close():
                return coords

    async def _search_target(
        self, target, parent_action_id: str = None, event_emitter=None, action_context: str = None
    ) -> tuple[int, int] | None:
        """Resolve target with find step emitted as action event."""
        # This call is itself a target-resolution attempt, whether it ends up
        # served from cache or via fresh CV - advance the counter either way.
        self.begin_resolution()
        self.last_target = target
        self.last_evidence = None

        # Apply smart defaults if no strategy specified
        if target.strategy is None:
            target.strategy = default_strategy(target)

        # Create and emit find step events
        find_action_id = f"find_step_{int(time.time() * 1000)}"
        find_step = None

        # Create target description (used for logging, whether events are emitted or not)
        target_desc = target.label if target else "target"

        # Determine explicit screenshot context if not provided
        if not action_context:
            if target.image:
                # Use image name without extension/path if possible
                try:
                    img_name = Path(target.image).stem
                    action_context = f"find_img_{img_name}"
                except (TypeError, ValueError):
                    action_context = "find_img"
            elif target.text:
                # Truncate text for filename safety
                safe_text = target.text[:20].replace(" ", "_")
                action_context = f"find_text_{safe_text}"
            elif target.position:
                action_context = f"find_pos_{target.position[0]}_{target.position[1]}"
            elif target.cell:
                action_context = "find_cell"
            else:
                action_context = "find_target"

        # Include strategy in description if available
        strategy_desc = ""
        if hasattr(target, 'strategy') and target.strategy:
            strategy_name = target.strategy.__class__.__name__
            strategy_desc = f" using {strategy_name}"

        if self.experiment_run_id and event_emitter:
            # Create find step action
            find_step = FindAction(
                description=f"finding {target_desc}{strategy_desc}", target_info=get_target_info(target)
            )

            # Emit find start event using existing unified pattern
            start_event = event_emitter.create_action_start_event(find_step, -1, find_action_id, parent_action_id)
            emit_action(self.experiment_run_id, start_event, find_action_id)

        # Cache reuse is automatic by default and only valid for the single
        # target-resolution attempt immediately following the one that populated it
        # (enforced by generation-checking in get_cached_match). A stale match must
        # never be reused implicitly across a target-resolution boundary (the old
        # time-based heuristic was removed because a "fresh" match can already be
        # off-screen after an action). Author sets use_cache: false to opt out and
        # force a fresh detection even when the generation would otherwise match.
        cached_match, cached_screenshot_path, cached_age = self.get_cached_match(target)
        should_use_cache = False

        if cached_match and getattr(target, 'use_cache', None) is not False:
            should_use_cache = True
            log.info(f"Using cached target (age: {cached_age:.2f}s)")

        if should_use_cache and cached_match:
            # One-shot consumption: drop the entry so it can't be reused again even if
            # a later action coincidentally lands on the same generation check.
            entry = self.last_match_cache.pop(self._cache_key(target))
            self.resolution_frame = entry.get('frame')

            # Use cached result effectively skipping new screenshot and expensive resolution
            return self._process_match_result(
                target,
                cached_match,
                cached_screenshot_path,
                start_time=time.time(),  # Fake start time for result structure
                find_step=find_step,
                find_action_id=find_action_id,
                parent_action_id=parent_action_id,
                event_emitter=event_emitter,
                from_cache=True,
            )

        try:
            # Get screenshot for target resolution
            start_time = time.time()
            screenshot_base64, screenshot_path = await self.get_current_screenshot_with_path(
                action_context=action_context
            )
            self.resolution_frame = screenshot_base64
            if not screenshot_base64:
                log.error("Failed to get screenshot for target resolution")

                # Emit find failure event
                if self.experiment_run_id and event_emitter:
                    execution_time = time.time() - start_time
                    find_result = ActionResult(
                        success=False, message="Failed to get screenshot", execution_time=execution_time
                    )
                    complete_event = event_emitter.create_action_complete_event(
                        find_step, -1, find_action_id, find_result, parent_action_id
                    )
                    emit_action(self.experiment_run_id, complete_event, find_action_id)

                return None

            # Log analysis step
            log.info(f"Analyzing screenshot for target: {target_desc}")

            # Resolve using MCP target resolver
            match = await self.target_resolver.resolve_target(target, screenshot_base64)
            execution_time = time.time() - start_time

            # Process the match result (calculate offsets, emit events, etc.)
            return self._process_match_result(
                target, match, screenshot_path, start_time, find_step, find_action_id, parent_action_id, event_emitter
            )

        except Exception as e:
            execution_time = time.time() - start_time if 'start_time' in locals() else 0
            log.error(f"Error resolving target: {e}", exc_info=True)

            # Emit find failure event
            if self.experiment_run_id and event_emitter:
                find_result = ActionResult(success=False, message=str(e), execution_time=execution_time)
                complete_event = event_emitter.create_action_complete_event(
                    find_step, -1, find_action_id, find_result, parent_action_id
                )
                emit_action(self.experiment_run_id, complete_event, find_action_id)

            return None

    def _process_match_result(
        self,
        target,
        match,
        screenshot_path,
        start_time,
        find_step,
        find_action_id,
        parent_action_id,
        event_emitter,
        from_cache=False,
    ):
        """Helper to process match result, applying offsets and emitting events."""
        execution_time = time.time() - start_time
        self.last_evidence = match.evidence if match else None

        # Apply offset if target found and offset specified
        if match and hasattr(target, 'offset') and target.offset:
            coords = match.coordinates
            final_x, final_y = coords
            offset = target.offset

            # Determine anchor point based on base
            anchor_x, anchor_y = coords  # Default to center (coordinates from resolver are usually center)

            # If we have region info, we can be more precise about anchors
            if match.region:
                rx, ry, rw, rh = match.region

                if offset.base == 'center':
                    anchor_x, anchor_y = rx + rw // 2, ry + rh // 2
                elif offset.base == 'top-left':
                    anchor_x, anchor_y = rx, ry
                elif offset.base == 'top-right':
                    anchor_x, anchor_y = rx + rw, ry
                elif offset.base == 'bottom-left':
                    anchor_x, anchor_y = rx, ry + rh
                elif offset.base == 'bottom-right':
                    anchor_x, anchor_y = rx + rw, ry + rh
                elif offset.base == 'center-left':
                    anchor_x, anchor_y = rx, ry + rh // 2
                elif offset.base == 'center-right':
                    anchor_x, anchor_y = rx + rw, ry + rh // 2
                elif offset.base == 'top-center':
                    anchor_x, anchor_y = rx + rw // 2, ry
                elif offset.base == 'bottom-center':
                    anchor_x, anchor_y = rx + rw // 2, ry + rh

            # Apply x/y offsets
            final_x = anchor_x + offset.x
            final_y = anchor_y + offset.y

            log.info(
                f"Applied offset {offset} to match at {coords}. Region: {match.region}. New coords: ({final_x}, {final_y})"
            )
            match.coordinates = (final_x, final_y)

        # Emit find complete event
        if self.experiment_run_id and event_emitter:
            success = match is not None
            coords = match.coordinates if match else None

            # Log target found status
            if success:
                msg_suffix = " (CACHED)" if from_cache else ""
                log.info(f"Target found at ({coords[0]}, {coords[1]}){msg_suffix}")
            else:
                log.error("Target not found")

            # Include screenshot path in result data
            data = {}
            if screenshot_path:
                data['screenshot_path'] = screenshot_path

            if from_cache:
                data['cached'] = True

            # Include matched text for text-based targeting (shows what OCR actually detected)
            if match and match.text and match.method == 'text':
                data['matched_text'] = match.text

            if self.last_evidence:
                data['match'] = self.last_evidence
            elif not match and self.target_resolver.last_near_miss:
                data['match'] = {'near_miss': self.target_resolver.last_near_miss}

            find_result = ActionResult(
                success=success,
                message="Target found" if success else "Target not found",
                execution_time=execution_time,
                coordinates=coords,
                data=data if data else None,
            )
            complete_event = event_emitter.create_action_complete_event(
                find_step, -1, find_action_id, find_result, parent_action_id
            )
            emit_action(self.experiment_run_id, complete_event, find_action_id)

        return match.coordinates if match else None

    async def execute_action_with_steps(
        self, action, execute_func, parent_action_id: str = None, event_emitter=None, action_context: str = None
    ) -> ActionResult:
        """Execute an action with steps for target resolution and execution."""
        try:
            # Resolve target with find step (emitted as action event)
            coords = await self.resolve_target_with_steps(
                action.target, parent_action_id, event_emitter, action_context=action_context
            )
            if not coords:
                hint = self.target_resolver.describe_near_miss()
                return ActionResult(success=False, message=f"Could not resolve target: {action.target.label}{hint}")

            x, y = int(coords[0]), int(coords[1])

            # Create and emit execution step events
            execute_action_id = f"execute_step_{int(time.time() * 1000)}"

            if self.experiment_run_id and event_emitter:
                # Create execution step action
                execute_step = ExecuteAction(description=f"executing at ({x}, {y})", coordinates=(x, y))

                # Emit execution start event using existing unified pattern
                start_event = event_emitter.create_action_start_event(
                    execute_step, -1, execute_action_id, parent_action_id
                )
                emit_action(self.experiment_run_id, start_event, execute_action_id)

            # Execute the action
            start_time = time.time()
            result = await execute_func(x, y)
            execution_time = time.time() - start_time
            execution_success = result.get('status') == 'success'

            # Log execution result
            if execution_success:
                log.info("Action executed successfully")
            else:
                log.error(f"Action execution failed: {result.get('message', 'Unknown error')}")

            # Emit execution complete event
            if self.experiment_run_id and event_emitter:
                execute_result = ActionResult(
                    success=execution_success,
                    message=result.get('message', ''),
                    execution_time=execution_time,
                    coordinates=(x, y),
                )
                complete_event = event_emitter.create_action_complete_event(
                    execute_step, -1, execute_action_id, execute_result, parent_action_id
                )
                emit_action(self.experiment_run_id, complete_event, execute_action_id)

            return ActionResult(
                success=execution_success,
                message=result.get('message', ''),
                coordinates=(x, y),
                data={
                    'target': serialize_target(action.target),
                    **({'match': self.last_evidence} if self.last_evidence else {}),
                },
            )

        except Exception as e:
            log.error(f"Error executing action with steps: {e}", exc_info=True)
            return ActionResult(success=False, message=str(e), data={'target': serialize_target(action.target)})

    async def get_current_screenshot(self) -> str | None:
        """
        Get current screenshot from WebSocket client.

        Returns:
            Base64 encoded screenshot data, None if failed
        """
        screenshot_data, _ = await self.get_current_screenshot_with_path()
        return screenshot_data

    async def get_current_screenshot_with_path(
        self, action_context: str | None = None
    ) -> tuple[str | None, str | None]:
        """
        Get current screenshot from WebSocket client and save to disk.

        Args:
            action_context: Optional context string (e.g., 'click_{target}') for filename

        Returns:
            Tuple of (base64_screenshot_data, relative_screenshot_path)
            Either can be None if failed
        """
        try:
            screenshot_base64 = await self._take_screenshot()
            if screenshot_base64:
                self.last_screenshot_base64 = screenshot_base64

                # Save screenshot to disk if debug mode is enabled
                screenshot_path = await self._save_debug_screenshot(screenshot_base64, action_context)

                log.debug("Screenshot captured")
                return screenshot_base64, screenshot_path
            log.error("Screenshot result missing image data")
            return None, None

        except (RuntimeError, OSError, KeyError) as e:
            log.error(f"Failed to capture screenshot: {e}")
            return None, None

    async def _take_screenshot(self) -> str | None:
        """One screenshot as base64 (GUI executor first, WebSocket fallback); None if neither works."""
        result = None
        if self.gui_executor:
            result = await self.gui_executor.screenshot()
            if result and result.get('status') == 'error':
                log.warning(f"GUI executor screenshot failed: {result.get('message')}. Falling back to WebSocket.")
                result = None  # forcing fallback
        if not result:
            log.debug("Using WebSocket client for screenshot")
            result = await self.client.screenshot()
        if result and 'image' in result:
            image = result['image']
            return str(image.get('data', image) if isinstance(image, dict) else image)
        return None

    async def capture_frame(self) -> str | None:
        """A screenshot for comparison only: not saved, not the failure-evidence frame."""
        try:
            return await self._take_screenshot()
        except (RuntimeError, OSError, KeyError, ConnectionError, TimeoutError) as e:
            log.warning(f"Failed to capture comparison screenshot: {e}")
            return None

    async def _save_debug_screenshot(self, screenshot_base64: str, action_context: str | None = None) -> str | None:
        """
        Save screenshot to disk for debugging purposes.

        Args:
            screenshot_base64: Base64 encoded screenshot data
            action_context: Optional context string description for the filename

        Returns:
            Relative path to saved screenshot file, or None if not saved
        """
        if not self.debug_screenshots or not self.screenshots_dir:
            return None

        try:
            # Create screenshots directory if it doesn't exist
            self.screenshots_dir.mkdir(parents=True, exist_ok=True)

            # Prepend action prefix (e.g. "a03") to find-step contexts for playbook-level identification
            if self.current_action_prefix and action_context:
                prefix_match = re.match(r'(a\d+)', self.current_action_prefix)
                if prefix_match and not re.match(r'a\d', action_context):
                    action_context = f"{prefix_match.group(1)}_{action_context}"

            # Format: {counter:03d}_{sanitized_context}.png OR {counter:03d}.png
            context_part = ""
            if action_context:
                # Sanitize context (remove non-alphanumeric except specific separators)
                sanitized = re.sub(r'[^a-zA-Z0-9_\-]', '_', action_context)
                # Collapse multiple underscores
                sanitized = re.sub(r'_+', '_', sanitized).strip('_')
                if sanitized:
                    context_part = f"_{sanitized}"

            filename = f"{self.screenshot_counter:03d}{context_part}.png"
            filepath = self.screenshots_dir / filename

            # Increment counter for next screenshot
            self.screenshot_counter += 1

            # Decode and save the image (recompressed losslessly in the background)
            store_screenshot(filepath, base64.b64decode(screenshot_base64))

            log.debug(f"Debug screenshot saved: {filepath}")

            # Append row to CSV manifest
            self._append_manifest_row(filename, action_context)

            # Return relative path (relative to run directory)
            return f"reporting/screenshots/{filename}"

        except (OSError, ValueError, binascii.Error) as e:
            log.error(f"Failed to save debug screenshot: {e}")
            return None

    def _append_manifest_row(self, filename: str, action_context: str | None = None) -> None:
        """Append a row to the screenshot manifest CSV.

        Parses action_index, action_type, detail, and phase from the action_context string
        and writes them alongside the counter, filename, and timestamp.
        """
        if not self.screenshots_dir:
            return

        manifest_path = self.screenshots_dir / "manifest.csv"

        try:
            # Write header on first call
            if not self._manifest_initialized:
                with open(manifest_path, 'w', newline='') as f:
                    writer = csv.writer(f)
                    writer.writerow(
                        ["counter", "filename", "action_index", "action_type", "detail", "phase", "timestamp"]
                    )
                self._manifest_initialized = True

            # Parse fields from action_context (e.g. "a03_click_L_img_button" or "a03_find_img_button")
            action_index = ""
            action_type = ""
            detail = ""
            phase = "post"

            if action_context:
                # Extract action index (a00, a01, ...)
                idx_match = re.match(r'a(\d+)_?(.*)', action_context)
                if idx_match:
                    action_index = idx_match.group(1).lstrip('0') or "0"
                    remainder = idx_match.group(2)
                else:
                    remainder = action_context

                # Detect phase
                if remainder.startswith("find_"):
                    phase = "find"
                    remainder = remainder[5:]  # strip "find_"
                elif remainder == "initial":
                    phase = "initial"
                    action_type = "initial"
                    remainder = ""

                # Extract action type and detail from remainder
                if remainder and action_type != "initial":
                    # Known type prefixes to split on
                    type_patterns = [
                        (r'^(click_[LRD])_?(.*)', None),
                        (r'^(key_hotkey)_?(.*)', None),
                        (r'^(key_type)_?(.*)', None),
                        (r'^(key)_?(.*)', None),
                        (r'^(scroll)_?(.*)', None),
                        (r'^(cmd)_?(.*)', None),
                        (r'^(goto)_?(.*)', None),
                        (r'^(drag)_?(.*)', None),
                        # Find-step targets (no action type prefix — use target type)
                        (r'^(img)_?(.*)', None),
                        (r'^(text)_?(.*)', None),
                        (r'^(pos)_?(.*)', None),
                    ]
                    matched = False
                    for pattern, _ in type_patterns:
                        m = re.match(pattern, remainder)
                        if m:
                            action_type = action_type or m.group(1)
                            detail = m.group(2).strip('_') if m.group(2) else ""
                            matched = True
                            break
                    if not matched:
                        action_type = action_type or remainder
                        detail = ""

            counter = self.screenshot_counter - 1  # counter was already incremented
            with open(manifest_path, 'a', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([counter, filename, action_index, action_type, detail, phase, f"{time.time():.3f}"])

        except OSError as e:
            log.warning(f"Failed to write manifest row: {e}")
