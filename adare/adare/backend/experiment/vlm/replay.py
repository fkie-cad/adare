"""Deterministic playbook replay (no LLM) with optional VLM self-heal.

Replay drives ADARE's existing :class:`ActionExecutor` +
:class:`MCPTargetResolver` — the same CV/OCR engine used by ordinary
experiments — over a recorded playbook. No vision model is involved.

If a click's target no longer matches (the CV engine returns nothing), and a
:class:`VLMClient` is supplied, the miss falls back to the vision model to
re-locate the element, clicks it directly over QMP, and re-crops the image
target in place so the playbook stays current across installer releases.
"""

from __future__ import annotations

import base64
import io
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

from adare.types.playbook import ClickAction, Target, WaitUntilAction, parse_playbook

from ..action_executor import ActionExecutor
from ..target_resolver import MCPConditionChecker, MCPTargetResolver
from .actions import _extract_json_object, parse_point
from .client import VLMClient
from .exceptions import VLMError

log = logging.getLogger(__name__)

_DEFAULT_MCP_GUI_URL = 'http://localhost:13109/mcp'
#: Half the side of the smallest crop that self-heal saves
_MIN_HALF_CROP = 8


@dataclass
class ReplayResult:
    success: bool
    total: int
    executed: int
    healed: list[int] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)


def _decode_png(b64: str) -> tuple[bytes, int, int]:
    png = base64.b64decode(b64)
    with Image.open(io.BytesIO(png)) as img:
        w, h = img.size
    return png, w, h


async def _capture(gui_executor) -> tuple[str, bytes, int, int]:
    result = await gui_executor.screenshot()
    if result.get('status') != 'success':
        raise VLMError(f'Screenshot failed during heal: {result.get("message")}')
    image = result.get('image')
    b64 = image.get('data') if isinstance(image, dict) else None
    b64 = b64 or result.get('screenshot')
    if not b64:
        raise VLMError('Screenshot result contained no image data during heal')
    png, w, h = _decode_png(b64)
    return b64, png, w, h


async def _locate(
    client: VLMClient,
    describe: str,
    goal: str,
    screenshot_b64: str,
    width: int,
    height: int,
    coord_space: str,
) -> tuple[int, int]:
    """Ask the vision model for the pixel coordinates of a described element."""
    prompt = (
        f'Goal context: {goal}\n\n'
        f'Locate this UI element on the screenshot: "{describe}".\n'
        'Reply with a single JSON object: {"x": <int>, "y": <int>} giving the '
        'point to click. Coordinates refer to the exact image shown.'
    )
    messages = [
        {
            'role': 'user',
            'content': [
                client.text_content(prompt),
                client.image_content(screenshot_b64),
            ],
        },
    ]
    reply = await client.chat(messages, temperature=0.0, max_tokens=200)
    return parse_point(_extract_json_object(reply), 'Locate reply', width, height, coord_space)


def _is_gate_of(gate, click: ClickAction) -> bool:
    """Whether ``gate`` is the ``wait_until`` the recorder puts before ``click``, on the same target."""
    waited_for = gate.condition.exists if isinstance(gate, WaitUntilAction) else None
    target = click.target
    return waited_for is not None and (waited_for.image, waited_for.text, waited_for.cell) == (
        target.image,
        target.text,
        target.cell,
    )


def _recrop(png: bytes, point: tuple[int, int], target: Target, image_path: Path) -> None:
    """Replace the image of *target* so that its center plus the target's offset is *point* again."""
    x, y = point
    if target.offset:
        x, y = x - target.offset.x, y - target.offset.y
    with Image.open(io.BytesIO(png)) as screen, Image.open(image_path) as old:
        # Smaller at a screen edge, so that the center stays where it has to be
        half_w = min(old.width // 2, x, screen.width - x)
        half_h = min(old.height // 2, y, screen.height - y)
        if min(half_w, half_h) < _MIN_HALF_CROP:
            raise ValueError(f'no usable crop around ({x}, {y})')
        cropped = screen.convert('RGB').crop((x - half_w, y - half_h, x + half_w, y + half_h))
    cropped.save(image_path)


async def _heal_click(
    gui_executor,
    client: VLMClient,
    action: ClickAction,
    img_dir: Path,
    goal: str,
    coord_space: str,
) -> bool:
    """Re-locate a missed click with the VLM, click it, and re-crop the target."""
    describe = action.description or action.target.label
    b64, png, w, h = await _capture(gui_executor)
    try:
        x, y = await _locate(client, describe, goal, b64, w, h, coord_space)
    except VLMError as exc:
        log.warning('Self-heal locate failed: %s', exc)
        return False

    click_type = action.type if action.type in ('left', 'right', 'double') else 'left'
    res = await gui_executor.click(x, y, click_type)
    if res.get('status') != 'success':
        log.warning('Self-heal click failed: %s', res.get('message'))
        return False

    # Patch the playbook's image target in place (same filename → stable YAML).
    if action.target.image:
        try:
            _recrop(png, (x, y), action.target, img_dir / action.target.image)
            log.info('Self-heal re-cropped image target %s', action.target.image)
        except (OSError, ValueError) as exc:
            log.warning('Self-heal re-crop failed (click still applied): %s', exc)
    return True


async def run_playbook(
    vm,
    playbook_path: str | Path,
    *,
    mcp_gui_url: str = _DEFAULT_MCP_GUI_URL,
    os_key: str = 'linux',
    heal: bool = False,
    client: VLMClient | None = None,
    coord_space: str = 'absolute',
    goal: str = '',
) -> ReplayResult:
    """Replay a recorded playbook against a running QEMU ``vm``.

    Like an experiment run it stops at the first failed step: a key such as Delete would hit something else.

    Args:
        vm: a started ``QEMUVM`` (host-side QMP GUI executor is selected
            automatically for QEMU).
        playbook_path: path to the ``.play.yaml`` playbook.
        mcp_gui_url: the MCP GUI (CV/OCR) server used by the resolver.
        heal: when True and ``client`` is set, fall back to the VLM on a
            click miss to re-locate + re-crop the target.
    """
    playbook_path = Path(playbook_path)
    playbook = parse_playbook(playbook_path)
    experiment_dir = playbook_path.parent
    img_dir = experiment_dir / 'img'

    resolver = MCPTargetResolver(
        experiment_dir=experiment_dir,
        mcp_gui_url=mcp_gui_url,
        vm_client=None,
        os_key=os_key,
    )
    checker = MCPConditionChecker(resolver)
    executor = ActionExecutor(
        websocket_client=None,
        target_resolver=resolver,
        condition_checker=checker,
        vm=vm,
        experiment_run_directory=experiment_dir,
        playbook=playbook,
    )
    gui_executor = executor.simple_actions.gui_executor

    healed: list[int] = []
    failures: list[dict[str, Any]] = []
    executed = 0

    for i, action in enumerate(playbook.actions):
        result = await executor.execute_action(action)
        executed += 1
        if result.success:
            continue

        recovered = False
        if heal and client is not None and isinstance(action, ClickAction):
            recovered = await _heal_click(gui_executor, client, action, img_dir, goal, coord_space)
            if recovered:
                healed.append(i)
                # The gate before the click waited for the image that was out of date
                if failures and failures[-1]['index'] == i - 1 and _is_gate_of(playbook.actions[i - 1], action):
                    failures.pop()

        if not recovered:
            failures.append(
                {
                    'index': i,
                    'action': type(action).__name__,
                    'message': result.message,
                }
            )
            following = playbook.actions[i + 1] if i + 1 < len(playbook.actions) else None
            if not (heal and client and isinstance(following, ClickAction) and _is_gate_of(action, following)):
                break  # only a click that may be healed is worth a try

    return ReplayResult(
        success=not failures,
        total=len(playbook.actions),
        executed=executed,
        healed=healed,
        failures=failures,
    )
