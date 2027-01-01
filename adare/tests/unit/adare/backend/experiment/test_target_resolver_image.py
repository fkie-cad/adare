"""Image targets: offset ``base`` honoured, floor filter, ``min_margin``.

The CV server is replaced by a fake MCP client, so these tests need no VM and no OpenCV.
"""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from adare.backend.experiment import target_resolver as tr
from adare.backend.experiment.execution.target_resolution import TargetResolutionExecutor
from adare.types.playbook import (
    ClickAction,
    Offset,
    SweepStrategy,
    Target,
    TopLeftStrategy,
)

pytestmark = pytest.mark.unit

SCREEN_B64 = base64.b64encode(b"not-an-image").decode()


def _fake_client(find_icon_result):
    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def call_tool(self, name, params):
            assert name == "find_icon"
            return SimpleNamespace(data=find_icon_result, content=[])

    return FakeClient


def _resolver(tmp_path, monkeypatch, find_icon_result, *, size=(20, 10), floor=0.7):
    img_dir = tmp_path / "img"
    img_dir.mkdir()
    Image.new("RGB", size, (255, 0, 0)).save(img_dir / "btn.png")
    monkeypatch.setattr("fastmcp.Client", _fake_client(find_icon_result))
    return tr.MCPTargetResolver(tmp_path, confidence_floor=floor)


@pytest.mark.asyncio
async def test_default_center_is_unchanged_and_has_no_region(tmp_path, monkeypatch):
    resolver = _resolver(tmp_path, monkeypatch, {"locations": [[100, 50]], "similarities": [0.95]})
    match = await resolver.resolve_target(Target(image="btn.png"), SCREEN_B64)
    assert match.coordinates == (100, 50)
    assert match.region is None  # byte-identical to the behaviour before G4


@pytest.mark.asyncio
async def test_center_offset_base_has_no_region(tmp_path, monkeypatch):
    resolver = _resolver(tmp_path, monkeypatch, {"locations": [[100, 50]], "similarities": [0.95]})
    target = Target(image="btn.png", offset=Offset(x=3, y=4, base="center"))
    match = await resolver.resolve_target(target, SCREEN_B64)
    assert match.region is None


@pytest.mark.asyncio
async def test_top_left_base_uses_server_size(tmp_path, monkeypatch):
    result = {"locations": [[100, 50]], "similarities": [0.95], "sizes": [[40, 20]]}
    resolver = _resolver(tmp_path, monkeypatch, result)
    target = Target(image="btn.png", offset=Offset(base="top-left"))
    match = await resolver.resolve_target(target, SCREEN_B64)
    assert match.region == (80, 40, 40, 20)


@pytest.mark.asyncio
async def test_non_center_base_falls_back_to_template_size(tmp_path, monkeypatch):
    resolver = _resolver(tmp_path, monkeypatch, {"locations": [[100, 50]], "similarities": [0.95]}, size=(20, 10))
    target = Target(image="btn.png", offset=Offset(base="bottom-right"))
    match = await resolver.resolve_target(target, SCREEN_B64)
    assert match.region == (90, 45, 20, 10)


def _final_point(match, offset):
    """Apply the offset exactly as TargetResolutionExecutor does."""
    executor = TargetResolutionExecutor(None, None)
    target = Target(image="btn.png", offset=offset)
    return executor._process_match_result(target, match, None, 0.0, None, "id", None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base,expected",
    [
        ("top-left", (90 + 5, 45 + 6)),
        ("top-right", (110 + 5, 45 + 6)),
        ("bottom-left", (90 + 5, 55 + 6)),
        ("bottom-right", (110 + 5, 55 + 6)),
        ("center-left", (90 + 5, 50 + 6)),
        ("center-right", (110 + 5, 50 + 6)),
        ("top-center", (100 + 5, 45 + 6)),
        ("bottom-center", (100 + 5, 55 + 6)),
        ("center", (105, 56)),
    ],
)
async def test_offset_base_end_to_end(tmp_path, monkeypatch, base, expected):
    resolver = _resolver(tmp_path, monkeypatch, {"locations": [[100, 50]], "similarities": [0.95]}, size=(20, 10))
    offset = Offset(x=5, y=6, base=base)
    match = await resolver.resolve_target(Target(image="btn.png", offset=offset), SCREEN_B64)
    assert _final_point(match, offset) == expected


@pytest.mark.asyncio
async def test_candidates_below_floor_are_dropped_before_strategy(tmp_path, monkeypatch):
    # TopLeft would pick the weak candidate at y=10; with the floor filter it picks the strong one.
    result = {"locations": [[10, 10], [200, 200]], "similarities": [0.55, 0.9]}
    resolver = _resolver(tmp_path, monkeypatch, result)
    match = await resolver.resolve_target(Target(image="btn.png", strategy=TopLeftStrategy()), SCREEN_B64)
    assert match.coordinates == (200, 200)


@pytest.mark.asyncio
async def test_only_weak_candidates_returns_none(tmp_path, monkeypatch):
    resolver = _resolver(tmp_path, monkeypatch, {"locations": [[10, 10]], "similarities": [0.65]})
    assert await resolver.resolve_target(Target(image="btn.png"), SCREEN_B64) is None


@pytest.mark.asyncio
async def test_sweep_index_counts_only_above_floor(tmp_path, monkeypatch):
    result = {"locations": [[10, 10], [20, 20], [30, 30]], "similarities": [0.5, 0.9, 0.8]}
    resolver = _resolver(tmp_path, monkeypatch, result)
    match = await resolver.resolve_target(Target(image="btn.png", strategy=SweepStrategy(index=0)), SCREEN_B64)
    assert match.coordinates == (20, 20)


@pytest.mark.asyncio
async def test_min_margin_rejects_a_close_runner_up(tmp_path, monkeypatch):
    result = {"locations": [[10, 10], [200, 200]], "similarities": [0.90, 0.88]}
    resolver = _resolver(tmp_path, monkeypatch, result)
    assert await resolver.resolve_target(Target(image="btn.png", min_margin=0.05), SCREEN_B64) is None


@pytest.mark.asyncio
async def test_min_margin_accepts_a_clear_winner(tmp_path, monkeypatch):
    result = {"locations": [[10, 10], [200, 200]], "similarities": [0.95, 0.75]}
    resolver = _resolver(tmp_path, monkeypatch, result)
    match = await resolver.resolve_target(Target(image="btn.png", min_margin=0.1), SCREEN_B64)
    assert match.coordinates == (10, 10)


@pytest.mark.asyncio
async def test_min_margin_ignores_below_floor_runner_up(tmp_path, monkeypatch):
    # The 0.69 candidate is under the floor, so it is not a runner-up.
    result = {"locations": [[10, 10], [200, 200]], "similarities": [0.72, 0.69]}
    resolver = _resolver(tmp_path, monkeypatch, result)
    match = await resolver.resolve_target(Target(image="btn.png", min_margin=0.1), SCREEN_B64)
    assert match.coordinates == (10, 10)


@pytest.mark.asyncio
async def test_min_margin_single_candidate_passes(tmp_path, monkeypatch):
    resolver = _resolver(tmp_path, monkeypatch, {"locations": [[10, 10]], "similarities": [0.8]})
    match = await resolver.resolve_target(Target(image="btn.png", min_margin=0.5), SCREEN_B64)
    assert match is not None


@pytest.mark.asyncio
async def test_without_min_margin_close_runner_up_is_accepted(tmp_path, monkeypatch):
    result = {"locations": [[10, 10], [200, 200]], "similarities": [0.90, 0.89]}
    resolver = _resolver(tmp_path, monkeypatch, result)
    match = await resolver.resolve_target(Target(image="btn.png"), SCREEN_B64)
    assert match.coordinates == (10, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("similarities", [[0.9999994, 1.0, 0.9999999], [1.0, 0.9999994, 0.9999999], [1.0, 1.0, 1.0]])
async def test_of_equal_copies_the_top_left_one_is_clicked(tmp_path, monkeypatch, similarities, caplog):
    result = {"locations": [[300, 80], [200, 50], [100, 80]], "similarities": similarities}
    resolver = _resolver(tmp_path, monkeypatch, result)
    match = await resolver.resolve_target(Target(image="btn.png"), SCREEN_B64)
    assert match.coordinates == (200, 50)
    assert "3 matches are equally good" in caplog.text


@pytest.mark.asyncio
async def test_a_copy_with_a_lower_score_is_still_a_copy(tmp_path, monkeypatch):
    """Another search method found it, so its score has another weight. The server compared the pictures."""
    places = {"locations": [[300, 80], [50, 20], [200, 50]], "similarities": [1.0, 0.96, 0.95]}
    resolver = _resolver(tmp_path, monkeypatch, {**places, "equal_to_best": [0, 2]})
    match = await resolver.resolve_target(Target(image="btn.png"), SCREEN_B64)
    assert match.coordinates == (200, 50)
    assert match.evidence["equal_copies"] == 2


@pytest.mark.asyncio
async def test_a_strategy_that_names_the_copy_is_not_ambiguous(tmp_path, monkeypatch):
    places = {"locations": [[300, 80], [200, 50]], "similarities": [1.0, 1.0], "equal_to_best": [0, 1]}
    resolver = _resolver(tmp_path, monkeypatch, places)
    match = await resolver.resolve_target(Target(image="btn.png", strategy=SweepStrategy(index=2)), SCREEN_B64)
    assert match.coordinates == (300, 80)
    assert "equal_copies" not in match.evidence


@pytest.mark.asyncio
async def test_a_better_match_wins_over_one_further_up(tmp_path, monkeypatch):
    result = {"locations": [[10, 10], [100, 80]], "similarities": [0.99, 0.995]}
    resolver = _resolver(tmp_path, monkeypatch, result)
    match = await resolver.resolve_target(Target(image="btn.png"), SCREEN_B64)
    assert match.coordinates == (100, 80)


def test_min_margin_validated():
    with pytest.raises(ValueError):
        Target(image="x.png", min_margin=1.5)


def test_min_margin_and_offset_are_stored_with_the_target():
    from adare.database.api.playbook import PlaybookApi

    api = PlaybookApi.__new__(PlaybookApi)
    stored = api._target_to_json(Target(image="x.png", min_margin=0.07, offset=Offset(base="top-left")))
    assert stored["min_margin"] == 0.07
    assert stored["offset"]["base"] == "top-left"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "near_miss, hint",
    [
        ({"location": [392, 578], "similarity": 0.757, "size": [31, 27]}, "Most similar: 76% at (392, 578)"),
        (None, None),
    ],
)
async def test_a_similar_place_is_named_but_not_clicked(tmp_path, monkeypatch, caplog, near_miss, hint):
    result = {"locations": [], "similarities": []} | ({"near_miss": near_miss} if near_miss else {})
    resolver = _resolver(tmp_path, monkeypatch, result)
    assert await resolver.resolve_target(Target(image="btn.png"), SCREEN_B64) is None
    assert "No match for image 'btn.png'" in caplog.text
    assert hint in caplog.text if hint else "Most similar" not in caplog.text


@pytest.mark.asyncio
async def test_a_click_records_how_its_target_was_found(tmp_path, monkeypatch):
    found = {'locations': [(50, 60), (150, 60)], 'similarities': [0.8, 0.97], 'sizes': [[20, 10], [22, 11]]}
    resolver = _resolver(tmp_path, monkeypatch, {**found, 'methods': ['orb', 'template']})
    executor = TargetResolutionExecutor(None, resolver)
    executor.get_current_screenshot_with_path = AsyncMock(return_value=('c2NyZWVu', None))
    action = ClickAction(target=Target(image='btn.png'))
    result = await executor.execute_action_with_steps(action, AsyncMock(return_value={'status': 'success'}))
    match = result.data['match']
    assert len(match.pop('image_sha256')) == 64
    assert match == {'similarity': 0.97, 'found_by': 'template', 'size': [22, 11], 'candidates': 2, 'runner_up': 0.8}

    resolver.mcp_client.call_tool = AsyncMock(return_value={'locations': []})
    result = await executor.execute_action_with_steps(action, AsyncMock())
    assert not result.success and executor.last_evidence is None
    assert 'Most similar' not in result.message

    near_miss = {'location': [392, 578], 'similarity': 0.757, 'size': [31, 27]}
    resolver.mcp_client.call_tool = AsyncMock(return_value={'locations': [], 'near_miss': near_miss})
    result = await executor.execute_action_with_steps(action, AsyncMock())
    assert not result.success
    assert result.message.startswith('Could not resolve target: btn.png. Most similar: 76% at (392, 578). ')
