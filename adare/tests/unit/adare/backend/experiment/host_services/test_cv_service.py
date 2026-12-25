"""CVService and the way of a ``visual.*`` test to the CV server.

The server is a real in-process FastMCP server; only the guest screenshot is faked.
"""

import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp import FastMCP
from PIL import Image

import adare
from adare.backend.experiment.execution.test_actions import TestActionsExecutor as ActionsExecutor
from adare.backend.experiment.host_services.cv_service import CVService
from adare.backend.experiment.host_services.screenshot_service import ScreenshotService
from adare.backend.experiment.target_resolver import CVServerClient, MCPTargetResolver
from adare.backend.experiment.test_loader import TestLoader
from adare.types.playbook import ActionTestAction
from adarelib.helper.module import import_module_from_pyfile

pytestmark = pytest.mark.unit

SHOT = {"image": {"data": base64.b64encode(b"screenshot").decode(), "format": "png"}, "offset": {"x": 7, "y": 3}}


@pytest.fixture
def cv_server():
    """A CV server that finds "Save" and every icon; ``calls`` holds the parameters it got."""
    server = FastMCP("cv")
    server.calls = []

    @server.tool
    def find_text(
        text: str, screenshot_base64: str, offset_x: int = 0, offset_y: int = 0, format: str = "json"
    ) -> dict:
        server.calls.append(("find_text", text, offset_x, offset_y))
        if text == "broken":
            return {"error": "OCR engine failed", "locations": []}
        return {"locations": [[10, 20]] if text == "Save" else []}

    @server.tool
    def find_icon(
        icon_base64: str,
        screenshot_base64: str,
        offset_x: int = 0,
        offset_y: int = 0,
        threshold: float = 0.5,
        max_results: int = 50,
    ) -> dict:
        server.calls.append(("find_icon", base64.b64decode(icon_base64)[:4], threshold, max_results))
        return {"locations": [[30, 40]]}

    @server.tool
    def get_all_text(screenshot_base64: str, offset_x: int = 0, offset_y: int = 0, format: str = "json") -> dict:
        return {"all_text": [{"text": "File"}]}

    return server


@pytest.fixture
def icon(tmp_path):
    (tmp_path / "img").mkdir()
    Image.new("RGB", (20, 10), (255, 0, 0)).save(tmp_path / "img" / "btn.png")
    return tmp_path / "img" / "btn.png"


@pytest.mark.asyncio
async def test_each_search_reaches_the_server(cv_server, icon):
    cv = CVService(CVServerClient(cv_server))
    assert await cv.find_text("Save", SHOT) == [[10, 20]]
    assert await cv.find_text("Other", SHOT) == []
    assert await cv.find_icon(icon, SHOT) == [[30, 40]]
    assert await cv.get_all_text(SHOT) == [{"text": "File"}]
    # Icons are searched with the confidence floor of click targets
    assert cv_server.calls[0] == ("find_text", "Save", 7, 3)
    assert cv_server.calls[2] == ("find_icon", b"\x89PNG", 0.7, 10)


@pytest.mark.asyncio
async def test_failed_search_raises(cv_server, icon):
    with pytest.raises(RuntimeError, match="OCR engine failed"):
        await CVService(CVServerClient(cv_server)).find_text("broken", SHOT)
    with pytest.raises(RuntimeError, match="CV server"):
        await CVService(CVServerClient("http://127.0.0.1:9/mcp")).find_icon(icon, SHOT)


@pytest.mark.asyncio
async def test_invalid_input(cv_server, icon):
    cv = CVService(CVServerClient(cv_server))
    with pytest.raises(ValueError, match="image"):
        await cv.find_text("Save", {})
    with pytest.raises(ValueError, match="data"):
        await cv.get_all_text({"image": {}})
    with pytest.raises(FileNotFoundError):
        await cv.find_icon(icon.with_name("missing.png"), SHOT)


async def _run_visual_test(monkeypatch, tmp_path, cv_server, function, **parameters):
    """Run one ``visual.*`` test the way the action executor does."""
    monkeypatch.setattr(ScreenshotService, "take", AsyncMock(return_value=SHOT))
    executor = ActionsExecutor(experiment_run_directory=tmp_path / "run")
    test = {"name": "t", "function": function, "parameter": parameters}
    loader = TestLoader.__new__(TestLoader)
    monkeypatch.setattr(loader, "resolve_test_with_runtime_context", AsyncMock(return_value=test), raising=False)
    monkeypatch.setattr(loader, "get_test_class", lambda name: _test_class(function), raising=False)
    executor.set_test_loader(loader)
    resolver = MCPTargetResolver(tmp_path, cv_server)
    machine = SimpleNamespace(client=None, simple_actions=SimpleNamespace(gui_executor=None))
    return await executor.execute_test(ActionTestAction(name="t"), None, resolver, action_executor=machine)


def _test_class(function):
    path = Path(adare.__file__).parent.parent / "appdata" / "testfunctions" / "visual" / "visual.py"
    return getattr(import_module_from_pyfile(path), function.replace(".", "_"))._test_class


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("function", "parameters", "passes"),
    [
        ("visual.exists", {"text": "Save"}, True),
        ("visual.exists", {"text": "Other"}, False),
        ("visual.exists", {"image": "img/btn.png"}, True),
        ("visual.not_exists", {"text": "Other"}, True),
        ("visual.not_exists", {"text": "broken"}, False),
    ],
)
async def test_visual_tests_ask_the_cv_server(monkeypatch, icon, cv_server, function, parameters, passes):
    result = await _run_visual_test(monkeypatch, icon.parents[1], cv_server, function, **parameters)
    assert result.success is passes, result
    assert cv_server.calls
