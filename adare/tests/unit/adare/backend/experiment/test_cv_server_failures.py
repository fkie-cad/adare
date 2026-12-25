"""A CV server that cannot search is an error, never "not found".

"Not found" makes ``not_exists`` conditions and ``visual.not_exists`` tests true, so a crashed
server would let a playbook go on, or a negative test pass, without anybody having looked.
The server here is a real in-process FastMCP server.
"""

import base64
import subprocess
import sys

import pytest
from fastmcp import FastMCP
from PIL import Image

from adare.backend.experiment import target_resolver as tr
from adare.types.playbook import ClosestToStrategy, ExistsCondition, NotExistsCondition, Target

pytestmark = pytest.mark.unit

SCREEN = base64.b64encode(b"screenshot").decode()
UNREACHABLE = "http://127.0.0.1:9/mcp"


def _server(result):
    """A CV server whose tools return ``result``, or raise it."""
    server = FastMCP("cv")

    def answer():
        if isinstance(result, Exception):
            raise result
        return result

    @server.tool
    def find_text(
        text: str,
        screenshot_base64: str,
        offset_x: int = 0,
        offset_y: int = 0,
        format: str = "json",
        match_mode: str = "substring",
    ) -> dict:
        return answer()

    @server.tool
    def find_icon(
        icon_base64: str, screenshot_base64: str, offset_x: int = 0, offset_y: int = 0, threshold: float = 0.7
    ) -> dict:
        return answer()

    @server.tool
    def get_all_text(screenshot_base64: str, offset_x: int = 0, offset_y: int = 0, format: str = "json") -> dict:
        return answer()

    return server


BROKEN_SERVERS = {
    "error result": _server({"error": "OCR engine failed", "locations": [], "count": 0}),
    "tool raises": _server(ValueError("boom")),
    "unreachable": UNREACHABLE,
}


@pytest.fixture(params=BROKEN_SERVERS)
def broken_server(request):
    return BROKEN_SERVERS[request.param]


@pytest.fixture
def experiment_dir(tmp_path):
    (tmp_path / "img").mkdir()
    Image.new("RGB", (20, 10), (255, 0, 0)).save(tmp_path / "img" / "btn.png")
    return tmp_path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [Target(text="Save"), Target(image="btn.png"), Target(text="Save", strategy=ClosestToStrategy(text="File"))],
    ids=["text", "image", "reference"],
)
async def test_failed_search_raises(broken_server, experiment_dir, target):
    resolver = tr.MCPTargetResolver(experiment_dir, broken_server)
    with pytest.raises(RuntimeError, match="OCR engine failed|boom|connect"):
        await resolver.resolve_target(target, SCREEN)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [Target(text="Save"), Target(image="btn.png")], ids=["text", "image"])
async def test_target_that_is_not_on_the_screen_is_none(experiment_dir, target):
    server = _server({"locations": [], "count": 0})
    assert await tr.MCPTargetResolver(experiment_dir, server).resolve_target(target, SCREEN) is None


@pytest.mark.asyncio
async def test_missing_image_file_is_named(experiment_dir):
    resolver = tr.MCPTargetResolver(experiment_dir, _server({"locations": []}))
    with pytest.raises(FileNotFoundError, match="nope.png"):
        await resolver.resolve_target(Target(image="nope.png"), SCREEN)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "condition", [NotExistsCondition(text="Error"), ExistsCondition(text="Ready")], ids=["not_exists", "exists"]
)
async def test_when_condition_is_not_decided_by_a_broken_server(broken_server, experiment_dir, condition):
    checker = tr.MCPConditionChecker(tr.MCPTargetResolver(experiment_dir, broken_server))
    with pytest.raises(RuntimeError, match="OCR engine failed|boom|connect"):
        await checker.check_conditions([condition], SCREEN)


@pytest.mark.asyncio
async def test_failure_evidence_does_without_ocr(broken_server, experiment_dir):
    """The OCR dump is collected after another failure, which it must not replace."""
    assert await tr.MCPTargetResolver(experiment_dir, broken_server).dump_all_text(SCREEN) is None


@pytest.mark.asyncio
async def test_ocr_dump(experiment_dir):
    server = _server({"all_text": [{"text": "File"}]})
    assert await tr.MCPTargetResolver(experiment_dir, server).dump_all_text(SCREEN) == [{"text": "File"}]


def test_target_resolver_does_not_import_fastmcp():
    """fastmcp takes about a second to import; every `adare dev` command imports the resolver."""
    code = "import sys, adare.backend.experiment.target_resolver; print('fastmcp' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "False"
