"""
Screenshot Service for Host-Side Tests.

The screen comes from the GUI executor of the run, like the screenshots of its GUI
actions: from QEMU itself in host GUI mode, else from the guest agent. Only the agent
knows windows.
"""

import logging
from typing import Any

from adare.backend.experiment.execution.agent_gui_executor import AgentGUIExecutor
from adare.backend.experiment.execution.gui_executor_interface import AbstractGUIExecutor

log = logging.getLogger(__name__)


def _checked(screenshot: dict[str, Any], x: int = 0, y: int = 0) -> dict[str, Any]:
    """The screenshot in the form host-side tests get it, unless the answer is an error instead of an image."""
    if not isinstance(screenshot, dict) or not screenshot.get('image'):
        message = screenshot.get('message') if isinstance(screenshot, dict) else screenshot
        raise RuntimeError(message or 'no image returned')
    return {'offset': {'x': x, 'y': y}, **screenshot}


class ScreenshotService:
    """Screenshots of the VM for host-side tests."""

    def __init__(self, websocket_client, gui_executor: AbstractGUIExecutor | None = None):
        """
        Args:
            websocket_client: WebSocket client connected to adarevm
            gui_executor: GUI executor of the run; without one the agent takes every screenshot
        """
        self.client = websocket_client
        self.gui_executor = gui_executor or AgentGUIExecutor(websocket_client)

    async def _window_screenshots(self, window: str) -> list[dict[str, Any]]:
        if not isinstance(self.gui_executor, AgentGUIExecutor):
            raise RuntimeError("'window' needs the agent GUI mode (settings.gui_execution_mode: agent)")
        answer = await self.client.screenshot_window(window)
        # The agent answers with a list, or with one error dict
        return [_checked(shot) for shot in (answer if isinstance(answer, list) else [answer])]

    async def take(self, window: str | None = None) -> dict[str, Any]:
        """
        Take screenshot from VM.

        Args:
            window: Optional window name/title to capture specific window.
                   If None, captures full screen.

        Returns:
            Screenshot dict with structure:
            {
                'image': {'data': base64_str, 'format': 'png'},
                'offset': {'x': int, 'y': int}
            }

        Raises:
            RuntimeError: If screenshot capture fails
            ValueError: If window is specified but not found
        """
        try:
            if window:
                log.debug(f"Screenshot Service: Capturing window '{window}'")
                screenshots = await self._window_screenshots(window)

                if not screenshots:
                    raise ValueError(f"Window not found: {window}")

                # Return first matching window screenshot
                screenshot = screenshots[0]
                log.debug(
                    f"Screenshot Service: Captured window '{window}' at offset ({screenshot.get('offset', {}).get('x', 0)}, {screenshot.get('offset', {}).get('y', 0)})"
                )
                return screenshot
            log.debug("Screenshot Service: Capturing full screen")
            screenshot = _checked(await self.gui_executor.screenshot())
            log.debug("Screenshot Service: Full screen captured")
            return screenshot

        except ValueError:
            # Re-raise ValueError as-is (window not found)
            raise
        except Exception as e:
            log.error(f"Screenshot Service: Capture failed: {e}", exc_info=True)
            raise RuntimeError(f"Screenshot capture failed: {e}") from e

    async def take_region(self, x: int, y: int, width: int, height: int) -> dict[str, Any]:
        """
        Take screenshot of specific screen region.

        Args:
            x: X coordinate of top-left corner
            y: Y coordinate of top-left corner
            width: Width of region
            height: Height of region

        Returns:
            Screenshot dict with structure:
            {
                'image': {'data': base64_str, 'format': 'png'},
                'offset': {'x': int, 'y': int}
            }

        Raises:
            ValueError: If region coordinates are invalid
            RuntimeError: If screenshot capture fails
        """
        if width <= 0 or height <= 0:
            raise ValueError(f"Invalid region size: {width}x{height}")

        try:
            log.debug(f"Screenshot Service: Capturing region ({x}, {y}, {width}x{height})")

            region = {'x': x, 'y': y, 'width': width, 'height': height}
            screenshot = _checked(await self.gui_executor.screenshot(region), x, y)

            log.debug(
                f"Screenshot Service: Region captured at offset ({screenshot.get('offset', {}).get('x', 0)}, {screenshot.get('offset', {}).get('y', 0)})"
            )
            return screenshot

        except Exception as e:
            log.error(f"Screenshot Service: Region capture failed: {e}", exc_info=True)
            raise RuntimeError(f"Region screenshot capture failed: {e}") from e

    async def take_all_windows(self, window_pattern: str) -> list[dict[str, Any]]:
        """
        Take screenshots of all windows matching a pattern.

        Args:
            window_pattern: Window name/title pattern to match

        Returns:
            List of screenshot dicts, one per matching window

        Raises:
            RuntimeError: If screenshot capture fails
        """
        try:
            log.debug(f"Screenshot Service: Capturing all windows matching '{window_pattern}'")
            screenshots = await self._window_screenshots(window_pattern)

            if not screenshots:
                log.warning(f"Screenshot Service: No windows found matching '{window_pattern}'")
                return []

            log.debug(f"Screenshot Service: Captured {len(screenshots)} windows")
            return screenshots

        except Exception as e:
            log.error(f"Screenshot Service: Window capture failed: {e}", exc_info=True)
            raise RuntimeError(f"Window screenshot capture failed: {e}") from e
