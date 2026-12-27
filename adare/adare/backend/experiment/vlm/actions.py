"""Action schema shared by the GUI agent and its playbook recorder.

The vision model replies with exactly one structured action per turn. This
module defines the vocabulary, the JSON contract sent to the model, and a
robust parser that tolerates chatty models (code fences, leading reasoning).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from .exceptions import VLMError

log = logging.getLogger(__name__)

# Action kinds the model may emit.
CLICK = 'click'
DOUBLE_CLICK = 'double_click'
DRAG = 'drag'
TYPE = 'type'
KEY = 'key'
SCROLL = 'scroll'
WAIT = 'wait'
NOTE = 'note'
DONE = 'done'
STEP_DONE = 'step_done'
RESTART_VM = 'restart_vm'

#: Actions at a point of the screen (``x``, ``y``)
POINTED = (CLICK, DOUBLE_CLICK, DRAG)

_KINDS = {*POINTED, TYPE, KEY, SCROLL, WAIT, NOTE, DONE, STEP_DONE, RESTART_VM}

# The human-readable schema handed to the model in the system prompt.
ACTION_SCHEMA_DOC = """\
Reply with a SINGLE JSON object (no prose outside it) describing the next
action. Fields depend on "action":

  {"reasoning": "<why>", "action": "click", "x": <int>, "y": <int>,
   "button": "left|right", "describe": "<what you are clicking, in words>"}
  {"reasoning": "...", "action": "double_click", "x": <int>, "y": <int>,
   "describe": "..."}
  {"reasoning": "...", "action": "drag", "x": <int>, "y": <int>,
   "to_x": <int>, "to_y": <int>, "describe": "<what you drag, in words>",
   "to_describe": "<where you drop it>"}
  {"reasoning": "...", "action": "type", "text": "<text to type>",
   "describe": "<the field being filled>"}
  {"reasoning": "...", "action": "key", "combo": "<e.g. enter, tab, ctrl+a>",
   "describe": "<intent>"}
  {"reasoning": "...", "action": "scroll", "direction": "up|down",
   "amount": <int>, "describe": "..."}
  {"reasoning": "...", "action": "wait",
   "until_describe": "<what should appear on screen before continuing>"}
  {"reasoning": "...", "action": "note"}          # observe, take no action
  {"reasoning": "...", "action": "step_done", "summary": "<what was accomplished>"}
  {"reasoning": "...", "action": "done", "summary": "<what was accomplished>"}
  {"reasoning": "...", "action": "restart_vm", "memory_mb": <int optional>,
   "reason": "<why the VM seems under-resourced/unresponsive>"}

Use "step_done" when the CURRENT sub-goal is satisfied (more sub-goals may
follow); use "done" only when the WHOLE goal is complete. When no sub-goal is
named, treat "step_done" and "done" the same.

Use "drag" to move something with the left button held down: files onto folders,
sliders, window borders, or to select text. Start on the item itself, end inside
the drop target, and check on the next screenshot that it worked.

Use "restart_vm" ONLY when the screen is persistently unresponsive across
several steps or you suspect the VM is under-resourced (e.g. the guest agent /
window keeps freezing). It cold-reboots the VM — optionally with more RAM via
"memory_mb" (in MB) — and DISCARDS all in-VM progress so far, so use it early
or as a last resort. After a restart you begin the goal again from a clean boot
on the resized VM. Omit "memory_mb" to reboot at the current size.

Coordinates MUST refer to the exact image you were shown."""


@dataclass
class AgentAction:
    """One parsed action from the model."""

    kind: str
    reasoning: str = ''
    describe: str = ''
    # click / double_click
    x: int | None = None
    y: int | None = None
    button: str = 'left'
    # drag: from (x, y) to here
    to_x: int | None = None
    to_y: int | None = None
    to_describe: str = ''
    # type
    text: str | None = None
    # key
    combo: str | None = None
    # scroll
    direction: str | None = None
    amount: int | None = None
    # wait
    until_describe: str | None = None
    # done
    summary: str = ''
    # restart_vm: optional new RAM size in MB (None -> reboot at current size)
    memory_mb: int | None = None
    # step_done: set True when the model signals the current sub-goal (not the
    # whole goal) is complete; the planning orchestrator ends the sub-goal run.
    step_done: bool = False
    raw: dict[str, Any] = field(default_factory=dict)
    # Transient, populated by the agent loop (not part of the model JSON
    # contract): the grounded element crop box the recorder should use for a
    # click, as ``[x1, y1, x2, y2]``. ``None`` -> recorder falls back to the
    # fixed box around the click point.
    crop_bbox: list[float] | None = None
    # Transient: the model's original click point before a LocateAnything
    # override (only set when locate_click actually moved x/y). Kept so the
    # visual step log can show where the click was moved FROM -> TO.
    vlm_point: tuple[int, int] | None = None

    @property
    def drag_ends(self) -> tuple[tuple[int, int], tuple[int, int]]:
        """Where a drag starts and ends."""
        if self.x is None or self.y is None or self.to_x is None or self.to_y is None:
            raise VLMError(f'{self.kind} action without a start and an end')
        return (self.x, self.y), (self.to_x, self.to_y)

    @property
    def where(self) -> str:
        """The point(s) of the action for people to read, or an empty string."""
        if self.kind == DRAG:
            return '{} -> {}'.format(*self.drag_ends)
        return f'({self.x}, {self.y})' if self.kind in POINTED and self.x is not None else ''


def _extract_json_object(reply: str) -> dict[str, Any]:
    """Pull the first ``{...}`` object out of a model reply (prose or a code fence around it is fine)."""
    text = reply.strip()
    fence = re.search(r'```(?:json)?\s*(?=\{)', text)
    start = fence.end() if fence else text.find('{')
    if start == -1:
        raise VLMError(f'No JSON object in model reply: {reply!r}')
    try:
        obj, _end = json.JSONDecoder().raw_decode(text, start)
    except json.JSONDecodeError as exc:
        raise VLMError(f'Malformed JSON in model reply: {exc}: {text[start:]!r}') from exc
    return obj


def _scale_coord(value: int, extent: int, coord_space: str) -> int:
    """Reconcile the model's coordinate convention to absolute pixels."""
    if coord_space == 'normalized_1000':
        return max(0, min(extent - 1, round(value / 1000.0 * extent)))
    return max(0, min(extent - 1, int(value)))


def _coerce_int(value) -> int:
    """Coerce a number a model gave (int/float/str) to int, or raise ValueError.

    Booleans are rejected (``True`` must not silently become ``1``). Any other value
    raises too, so the caller can turn it into a *repairable* ``VLMError`` rather
    than letting an unhandled ``TypeError`` abort the whole run.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f'not a number: {value!r}')
    try:
        return int(float(value))
    except OverflowError as exc:
        raise ValueError(f'not a finite number: {value!r}') from exc


def _normalize_point(x_raw, y_raw):
    """Normalise a model's click point when it uses list-valued coordinates.

    Some vision models return the point packed into a single field —
    ``x: [px, py]`` (often with ``y`` omitted), or nested as ``x: [[px, py]]`` —
    or wrap each coordinate in a list (``x: [px]``). Returns ``(x, y)`` as raw
    scalars (``None`` where unrecoverable, so the caller raises a repairable
    "missing x/y").
    """
    # Unwrap one nested level: [[px, py]] -> [px, py].
    if isinstance(x_raw, (list, tuple)) and len(x_raw) == 1 and isinstance(x_raw[0], (list, tuple)):
        x_raw = x_raw[0]
    # A 2+ element point in x with no usable y -> x carries the whole point.
    y_empty = y_raw is None or (isinstance(y_raw, (list, tuple)) and not y_raw)
    if isinstance(x_raw, (list, tuple)) and len(x_raw) >= 2 and y_empty:
        return x_raw[0], x_raw[1]
    # Otherwise take the first element of any list-valued coordinate.
    if isinstance(x_raw, (list, tuple)):
        x_raw = x_raw[0] if x_raw else None
    if isinstance(y_raw, (list, tuple)):
        y_raw = y_raw[0] if y_raw else None
    return x_raw, y_raw


def parse_point(obj: dict[str, Any], what: str, width: int, height: int, coord_space: str) -> tuple[int, int]:
    """The ``x``/``y`` of a model reply in absolute pixels; :class:`VLMError` when they are unusable."""
    # Models sometimes pack the point into one list field or wrap coords in lists
    x_raw, y_raw = _normalize_point(obj.get('x'), obj.get('y'))
    if x_raw is None or y_raw is None:
        raise VLMError(f'{what} missing x/y: {obj!r}')
    try:
        x, y = _coerce_int(x_raw), _coerce_int(y_raw)
    except ValueError as exc:
        raise VLMError(f'{what} has non-numeric x/y ({x_raw!r}, {y_raw!r}): {obj!r}') from exc
    return _scale_coord(x, width, coord_space), _scale_coord(y, height, coord_space)


def _parse_drag(action: AgentAction, obj: dict[str, Any], width: int, height: int, coord_space: str) -> None:
    action.x, action.y = parse_point(obj, 'start of the drag action', width, height, coord_space)
    end = {'x': obj.get('to_x'), 'y': obj.get('to_y')}
    action.to_x, action.to_y = parse_point(end, 'end of the drag action (to_x, to_y)', width, height, coord_space)
    if (action.x, action.y) == (action.to_x, action.to_y):
        raise VLMError(f'drag action ends where it starts: {obj!r}')
    action.to_describe = str(obj.get('to_describe', ''))
    action.describe = action.describe or 'item'


def parse_action(
    reply: str,
    *,
    coord_space: str = 'absolute',
    screen_width: int | None = None,
    screen_height: int | None = None,
) -> AgentAction:
    """Parse a model reply into an :class:`AgentAction`.

    Click coordinates are converted to absolute pixels using ``coord_space``
    and the current screen dimensions.

    Raises:
        VLMError: if the reply is not a recognised action.
    """
    obj = _extract_json_object(reply)
    kind = str(obj.get('action', '')).strip().lower()
    if kind not in _KINDS:
        raise VLMError(f'Unknown action {kind!r} in reply: {obj!r}')

    action = AgentAction(
        kind=kind,
        reasoning=str(obj.get('reasoning', '')),
        describe=str(obj.get('describe', '')),
        raw=obj,
    )

    if kind in (CLICK, DOUBLE_CLICK):
        action.x, action.y = parse_point(obj, f'{kind} action', screen_width or 1, screen_height or 1, coord_space)
        action.button = str(obj.get('button', 'left')).lower()
    elif kind == DRAG:
        _parse_drag(action, obj, screen_width or 1, screen_height or 1, coord_space)
    elif kind == TYPE:
        action.text = str(obj.get('text', ''))
    elif kind == KEY:
        combo = obj.get('combo') or obj.get('key')
        if not combo:
            raise VLMError(f'key action missing combo: {obj!r}')
        action.combo = str(combo)
    elif kind == SCROLL:
        action.direction = str(obj.get('direction', 'down')).lower()
        amount = obj.get('amount', 3)
        try:
            action.amount = _coerce_int(amount)
        except ValueError as exc:
            raise VLMError(f'scroll action has non-numeric amount ({amount!r}): {obj!r}') from exc
    elif kind == WAIT:
        action.until_describe = str(obj.get('until_describe', '')) or None
    elif kind in (DONE, STEP_DONE):
        action.summary = str(obj.get('summary', ''))
        action.step_done = kind == STEP_DONE
    elif kind == RESTART_VM:
        # "reason" is folded into describe/reasoning for the step log; memory_mb
        # is optional and only coerced when present (a bad value is repairable).
        reason = obj.get('reason')
        if reason and not action.describe:
            action.describe = str(reason)
        mem_raw = obj.get('memory_mb')
        if mem_raw is not None:
            try:
                action.memory_mb = _coerce_int(mem_raw)
            except ValueError as exc:
                raise VLMError(f'restart_vm action has non-numeric memory_mb ({mem_raw!r}): {obj!r}') from exc

    return action
