"""
Computer Vision Service for Host-Side Tests.

This service provides a clean abstraction over the MCP CV server,
allowing host-side tests to perform visual analysis (text/icon detection)
without directly coupling to the MCP client implementation.
"""

import base64
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


def _screenshot_params(screenshot_data: dict[str, Any]) -> dict[str, Any]:
    """Screenshot and offset parameters that all CV tools share."""
    if not screenshot_data or 'image' not in screenshot_data:
        raise ValueError("Invalid screenshot data: missing 'image' key")
    offset = screenshot_data.get('offset') or {}
    try:
        data = screenshot_data['image']['data']
    except KeyError as e:
        raise ValueError(f"Screenshot data missing required field: {e}") from e
    return {'screenshot_base64': data, 'offset_x': offset.get('x', 0), 'offset_y': offset.get('y', 0)}


class CVService:
    """
    Computer Vision service using MCP CV server for visual analysis.

    This service wraps the MCP client's CV tools (find_text, find_icon, get_all_text)
    and provides a clean, testable interface for host-side tests.
    """

    def __init__(self, mcp_client):
        """
        Initialize CV service.

        Args:
            mcp_client: ``target_resolver.CVServerClient`` (or anything with its ``call_tool``);
                it raises a RuntimeError when the search could not be done, so that a
                broken CV server is never read as "not on the screen"
        """
        self.mcp_client = mcp_client

    async def find_text(self, text: str, screenshot_data: dict[str, Any], format: str = "json") -> list[dict[str, Any]]:
        """
        Find text in screenshot.

        Args:
            text: Text to search for
            screenshot_data: Screenshot dict with 'image' and 'offset' keys
            format: Output format ('json' or 'csv')

        Returns:
            List of location dicts with coordinates

        Raises:
            ValueError: If screenshot data is invalid
            RuntimeError: If CV server call fails
        """
        params = {'text': text, **_screenshot_params(screenshot_data), 'format': format}
        locations = (await self.mcp_client.call_tool('find_text', params)).get('locations', [])
        log.debug(f"CV Service: Found {len(locations)} matches for text '{text}'")
        return locations

    async def find_icon(
        self, icon_path: Path, screenshot_data: dict[str, Any], threshold: float = 0.7, max_results: int = 10
    ) -> list[dict[str, Any]]:
        """
        Find icon/image in screenshot.

        Args:
            icon_path: Path to icon image file
            screenshot_data: Screenshot dict with 'image' and 'offset' keys
            threshold: Matching threshold (0.0 to 1.0); the default is the one click targets
                use, below it key-point matches appear on screens without the icon
            max_results: Maximum number of results to return

        Returns:
            List of location dicts with coordinates

        Raises:
            FileNotFoundError: If icon file doesn't exist
            ValueError: If screenshot data is invalid
            RuntimeError: If CV server call fails
        """
        if not icon_path.exists():
            raise FileNotFoundError(f"Icon file not found: {icon_path}")
        params = _screenshot_params(screenshot_data)
        try:
            icon_base64 = base64.b64encode(icon_path.read_bytes()).decode('utf-8')
        except OSError as e:
            raise FileNotFoundError(f"Failed to read icon file {icon_path}: {e}") from e

        params = {'icon_base64': icon_base64, **params, 'threshold': threshold, 'max_results': max_results}
        locations = (await self.mcp_client.call_tool('find_icon', params)).get('locations', [])
        log.debug(f"CV Service: Found {len(locations)} matches for icon '{icon_path.name}'")
        return locations

    async def get_all_text(self, screenshot_data: dict[str, Any], format: str = "json") -> list[dict[str, Any]]:
        """
        Extract all text from screenshot using OCR.

        Args:
            screenshot_data: Screenshot dict with 'image' and 'offset' keys
            format: Output format ('json' or 'csv')

        Returns:
            List of text detection dicts with text and coordinates

        Raises:
            ValueError: If screenshot data is invalid
            RuntimeError: If CV server call fails
        """
        params = {**_screenshot_params(screenshot_data), 'format': format}
        all_text = (await self.mcp_client.call_tool('get_all_text', params)).get('all_text', [])
        log.debug(f"CV Service: Extracted {len(all_text)} text elements")
        return all_text
