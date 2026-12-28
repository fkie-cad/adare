"""Record agent actions into a replayable ADARE ``Playbook``.

Each executed agent action is converted into a playbook action and appended
to an in-memory list; :meth:`PlaybookRecorder.finalize` writes it out as
``parse_playbook``-compatible YAML. Per click we build a robust ``image:``
target (a crop of the pre-click screenshot, saved under ``img/``) so the
deterministic CV/OCR replay engine can re-find it with no LLM. The model's
natural-language ``describe`` lands in the action ``description`` and in a
sidecar ``*.meta.json`` used by the self-heal path to re-plan and re-crop.
"""

from __future__ import annotations

import copy
import io
import json
import logging
import re
from pathlib import Path
from typing import Any

import yaml
from PIL import Image

from .crop_check import NEARBY, ClickCrop, choose_crop, is_visible
from .effect_choice import Check, ScreenSearch, choose_check
from .exceptions import PlaybookRecordingError
from .target_choice import prove_picture
from .text_target import read_reliably, target_by_text

log = logging.getLogger(__name__)

# Timeout (seconds) for the wait_until gate recorded before every click and drag, so it
# only fires once its image target is actually present on screen.
_CLICK_WAIT_TIMEOUT = 30.0

# How long a replay waits for a generated ``verify:`` / step-boundary image to appear.
_VERIFY_TIMEOUT = 5.0
# Reading a full screen takes seconds, and once may be too early
_VERIFY_TEXT_TIMEOUT = 12.0
_STEP_DONE_TIMEOUT = 30.0
# Seconds: after every step; more where nothing shows that the step is done; between two looks for a target
_IDLE, _PAUSE, _LOOK_EVERY = 0.5, 2.5, 0.5
# Recorded kinds whose effect gets a generated ``verify:``
_VERIFIABLE = ('click', 'drag', 'keyboard')
# Sidecar kinds that name what the step is about
_NAMED = ('click', 'drag', 'type')


def _near(crop: ClickCrop) -> dict[str, Any]:
    """Of the places that look like *crop*, the one where it was recorded, and no other if that one is covered."""
    x, y = crop.center
    limit = {} if crop.empty else {'max_distance': NEARBY}  # a search finds an empty picture anywhere
    return {'ClosestToStrategy': {'x': x, 'y': y, **limit}}


def _is_open(action: dict[str, Any]) -> bool:
    """Whether a replay cannot tell if this action has done its work."""
    kind, body = next(iter(action.items()))
    return kind not in ('wait_until', 'idle', 'test') and not {'verify', 'until'} & body.keys()


def _slugify(text: str, *, max_len: int = 32) -> str:
    slug = re.sub(r'[^a-z0-9]+', '_', (text or '').lower()).strip('_')
    return slug[:max_len] or 'target'


def crop_box(
    screenshot_png_bytes: bytes,
    box: tuple[float, float, float, float] | list[float],
) -> list[int]:
    """The exact ``[x1, y1, x2, y2]`` box, clamped to the image.

    Used when a grounding backend (e.g. LocateAnything) returns a precise
    element bounding box, so the recorded image target is the tight icon crop
    instead of a box around the click. Returns an integer
    ``[left, top, right, bottom]`` guaranteed to be non-empty.
    """
    try:
        img = Image.open(io.BytesIO(screenshot_png_bytes)).convert('RGB')
    except (OSError, ValueError) as exc:
        raise PlaybookRecordingError(f'Could not decode screenshot for crop: {exc}') from exc
    w, h = img.size
    x1, y1, x2, y2 = box
    left = max(0, min(w - 1, int(round(x1))))
    top = max(0, min(h - 1, int(round(y1))))
    right = max(left + 1, min(w, int(round(x2))))
    bottom = max(top + 1, min(h, int(round(y2))))
    return [left, top, right, bottom]


class PlaybookRecorder:
    """Accumulates playbook actions and writes YAML + a sidecar + image crops."""

    def __init__(
        self,
        playbook_path: str | Path,
        *,
        settings: dict[str, Any] | None = None,
        goal: str = '',
        source: str = 'a run of the GUI agent',
    ):
        self.playbook_path = Path(playbook_path)
        self.img_dir = self.playbook_path.parent / 'img'
        self.img_dir.mkdir(parents=True, exist_ok=True)
        self.meta_path = self.playbook_path.with_suffix('.meta.json')

        self._settings = settings or {'idle': _IDLE, 'timeout': 1800}
        self._goal = goal
        self._source = source
        self._actions: list[dict[str, Any]] = []
        self._meta: list[dict[str, Any]] = []
        self._tests: list[dict[str, Any]] = []
        self._variables: dict[str, Any] = {}
        self._step = 0
        self._last_scroll: tuple[dict[str, Any], bytes] | None = None  # the step, and the screen before it
        #: Targets of the last step: (target, its crop, the recorded point)
        self._last_targets: list[tuple[dict[str, Any], ClickCrop, tuple[int, int]]] = []

    # -- rollback (for the planning orchestrator) ---------------------------

    def mark(self) -> tuple[int, int, int, int, dict[str, Any]]:
        """Snapshot the recorder position so a failed sub-goal can be discarded.

        Returns an opaque token — the lengths of the action / meta / test lists,
        the step counter, and a copy of the variables — to hand back to
        :meth:`rollback`. Taken by the planning agent *before* it attempts a
        sub-goal, so a dead end can undo exactly the steps it recorded.
        """
        return (len(self._actions), len(self._meta), len(self._tests), self._step, dict(self._variables))

    def rollback(self, mark: tuple[int, int, int, int, dict[str, Any]]) -> None:
        """Discard everything recorded since ``mark`` (from :meth:`mark`).

        Truncates the action / meta / test lists back to their marked lengths
        and restores the step counter and variables. A ``record_click`` appends
        *two* actions/meta (the wait gate + the click), but truncation is by the
        saved length, so partial blocks are removed cleanly. Any crop PNGs
        written under ``img/`` since the mark are left on disk (harmless — only
        filenames referenced by the truncated actions replay).
        """
        actions_len, meta_len, tests_len, step, variables = mark
        del self._actions[actions_len:]
        del self._meta[meta_len:]
        del self._tests[tests_len:]
        self._step = step
        self._variables = dict(variables)

    # -- settings / restart -------------------------------------------------

    def set_vm_memory(self, memory_mb: int) -> None:
        """Persist the working VM RAM (MB) into the playbook ``settings:`` block.

        Written whenever the agent restarts the VM with more memory (or at
        finalize) so future runs/replays boot at this size without rediscovery.
        """
        self._settings['vm_memory'] = int(memory_mb)

    def reset_recorded_actions(self) -> None:
        """Drop all recorded actions/meta/tests/variables after a cold restart.

        A RAM change requires a cold reboot, which invalidates every prior
        screenshot/click, so the fresh attempt re-drives the goal from scratch.
        Settings — including a persisted ``vm_memory`` — are intentionally kept.
        """
        self._actions.clear()
        self._meta.clear()
        self._tests.clear()
        self._variables.clear()
        self._step = 0

    # -- helpers ------------------------------------------------------------

    def _next_index(self) -> int:
        self._step += 1
        return self._step

    def _save_crop(
        self,
        screenshot_png_bytes: bytes,
        x: int,
        y: int,
        slug: str,
        bbox: tuple[float, float, float, float] | list[float] | None = None,
    ) -> tuple[str, ClickCrop]:
        """Crop the click's image target and save it under ``img/``.

        The crop starts as ``bbox`` (a precise ``[x1, y1, x2, y2]`` from a
        grounding backend) or a small box around (x, y), and grows while
        another place of the screen looks like it. Returns the bare filename
        (as referenced by the playbook) and the crop.
        """
        element = crop_box(screenshot_png_bytes, bbox) if bbox is not None else None
        try:
            crop = choose_crop(screenshot_png_bytes, (x, y), element)
        except ValueError as exc:
            raise PlaybookRecordingError(f'Could not decode screenshot for crop: {exc}') from exc
        filename = f'step_{self._step:03d}_{slug}.png'
        (self.img_dir / filename).write_bytes(crop.png)
        return filename, crop

    def _image_target(self, filename: str, crop: ClickCrop, point: tuple[int, int]) -> dict[str, Any]:
        """The playbook target that leads back to the recorded point."""
        target: dict[str, Any] = {'image': filename}
        if any(crop.offset):
            target['offset'] = {'x': crop.offset[0], 'y': crop.offset[1]}
        if not crop.unique:
            # Several places look like this: take the one where it was recorded
            target['strategy'] = _near(crop)
        self._last_targets.append((target, crop, point))
        return target

    @property
    def unclear(self) -> bool:
        """Whether text would help: another place looks like a target of the last step."""
        return any(crop.unclear for _, crop, _ in self._last_targets)

    def use_texts(self, png: bytes, texts: list[dict[str, Any]]) -> None:
        """Use the *texts* of the recorded screen *png* for the unclear targets of the last step."""
        for target, crop, point in list(self._last_targets):
            if not crop.unclear:
                continue
            change = target_by_text(png, point, texts, beside=crop.ambiguous)
            if not change:
                if crop.ambiguous and crop.by_position:
                    # Only a detail sets it apart, maybe a passing one: a message that covers the name of an icon
                    self._use_picture(target, crop.by_position, True)
                continue
            image = target['image']
            gate = self._actions[-2]['wait_until']['condition'] if len(self._actions) > 1 else {}
            if gate.get('exists') == {'image': image}:
                gate['exists'] = {
                    key: dict(v) if isinstance(v, dict) else v for key, v in change.items() if key != 'offset'
                }
            target.clear()
            target.update(change)
            self._scroll_until_visible(crop)
            self._meta[-1].setdefault('by_text', {})[image] = change

    async def settle_targets(self, png: bytes, search: ScreenSearch) -> bool:
        """Make the targets of the last step ones that a replay finds, on the recorded screen *png* at least.

        Returns whether it does, as far as *search* can tell.
        """
        if search.read_texts and self.unclear:
            self.use_texts(png, await read_reliably(search.read_texts, png))
        proven = True
        for target, crop, point in list(self._last_targets):
            if not search.places or 'image' not in target or crop.empty:
                continue
            by_position = 'strategy' in target
            choice = await prove_picture(png, point, crop, by_position, search.places)
            if choice is None:
                proven = False
                self._meta[-1].setdefault('not_found_again', []).append(target['image'])
            elif choice != (crop, by_position):
                self._use_picture(target, *choice)
        return proven

    def _use_picture(self, target: dict[str, Any], crop: ClickCrop, by_position: bool) -> None:
        image = target['image']
        (self.img_dir / image).write_bytes(crop.png)
        target.clear()
        target['image'] = image
        if by_position:
            target['strategy'] = _near(crop)
        if any(crop.offset):
            target['offset'] = dict(zip('xy', crop.offset, strict=True))
        self._last_targets = [(t, crop if t is target else c, point) for t, c, point in self._last_targets]
        for meta in (self._meta[-1], self._meta[-1].get('src', {}), self._meta[-1].get('dst', {})):
            if meta.get('image') == image:
                meta.update(crop_box=crop.box, lookalike=round(crop.lookalike, 3))

    def _scroll_until_visible(self, crop: ClickCrop) -> None:
        """If the scroll before this step brought its target into view, a replay scrolls until it is there."""
        if (
            not self._last_scroll
            or len(self._actions) < 3
            or self._actions[-3].get('scroll') is not self._last_scroll[0]
        ):
            return
        scroll, before = self._last_scroll
        if not is_visible(before, crop.png):
            scroll['until'] = copy.deepcopy(self._actions[-2]['wait_until']['condition']['exists'])

    def _add_gate(self, step: int, filename: str, describe: str, action: str, timeout: float) -> None:
        """Wait for the image of the next *action*, so that it does not go into the void."""
        self._actions.append(
            {
                'wait_until': {
                    'condition': {'exists': {'image': filename}},
                    'timeout': timeout,
                    'description': f'wait for {describe} before {action}',
                }
            }
        )
        self._meta.append({'step': step, 'kind': f'wait_before_{action}', 'image': filename, 'describe': describe})

    # -- recording API ------------------------------------------------------

    def record_click(
        self,
        screenshot_png_bytes: bytes,
        x: int,
        y: int,
        describe: str,
        *,
        button: str = 'left',
        double: bool = False,
        bbox: tuple[float, float, float, float] | list[float] | None = None,
        wait: float = _CLICK_WAIT_TIMEOUT,
    ) -> None:
        """Record a click as an image-targeted ``ClickAction``.

        When ``bbox`` is supplied (a precise element box from a grounding
        backend such as LocateAnything) the recorded image target is that exact
        crop; otherwise a small box around (x, y) is used. Either way the
        target replays deterministically through the CV matcher — no model is
        needed at replay time. The target's offset leads from the crop's centre
        to (x, y), which differ at a screen edge (see :mod:`.crop_check`).
        """
        slug = _slugify(describe)
        # The wait gate is its own step and precedes the click, so the click's
        # image filename is numbered against the click step below.
        self._last_targets = []
        wait_idx = self._next_index()
        idx = self._next_index()
        filename, crop = self._save_crop(screenshot_png_bytes, x, y, slug, bbox=bbox)
        self._add_gate(wait_idx, filename, describe, 'click', wait)

        click_type = 'double' if double else button
        self._actions.append(
            {
                'click': {
                    'target': self._image_target(filename, crop, (x, y)),
                    'type': click_type,
                    'description': describe,
                }
            }
        )
        meta: dict[str, Any] = {
            'step': idx,
            'kind': 'click',
            'image': filename,
            'coords': [x, y],
            'crop_box': crop.box,
            'lookalike': round(crop.lookalike, 3),
            'describe': describe,
            'click_type': click_type,
        }
        if bbox is not None:
            meta['grounding'] = 'locate_anything'
            meta['element_bbox'] = [float(v) for v in bbox]
        self._meta.append(meta)
        self._scroll_until_visible(crop)

    def record_drag(
        self,
        screenshot_png_bytes: bytes,
        start: tuple[int, int],
        end: tuple[int, int],
        describe: str,
        to_describe: str = '',
        *,
        wait: float = _CLICK_WAIT_TIMEOUT,
    ) -> None:
        """Record a drag from *start* to *end*, both as images like the target of a click.

        Both come from the screen before the drag, on which a replay looks for them too.
        """
        self._last_targets = []
        wait_idx, idx = self._next_index(), self._next_index()
        body, meta = {}, {}
        for side, point, words in (('src', start, describe), ('dst', end, to_describe)):
            filename, crop = self._save_crop(screenshot_png_bytes, *point, f'{side}_{_slugify(words)}')
            body[side] = self._image_target(filename, crop, point)
            meta[side] = {'image': filename, 'coords': list(point), 'crop_box': crop.box}
            meta[side]['lookalike'] = round(crop.lookalike, 3)
        self._add_gate(wait_idx, body['src']['image'], describe, 'drag', wait)
        description = f'{describe} to {to_describe}' if to_describe else describe
        self._actions.append({'drag': {**body, 'description': description}})
        self._meta.append({'step': idx, 'kind': 'drag', 'describe': description, **meta})
        self._scroll_until_visible(self._last_targets[0][1])

    def record_type(self, text: str, describe: str = '') -> None:
        self._pause_before_key()
        idx = self._next_index()
        self._actions.append({'keyboard': {'text': text, 'description': describe}})
        self._meta.append({'step': idx, 'kind': 'type', 'text': text, 'describe': describe})

    def record_key(self, combo: str, describe: str = '') -> None:
        self._pause_before_key()
        idx = self._next_index()
        combo = combo.strip()
        if '+' in combo:
            keyboard: dict[str, Any] = {'combination': [k.strip() for k in combo.split('+')]}
        else:
            keyboard = {'key': combo}
        keyboard['description'] = describe
        self._actions.append({'keyboard': keyboard})
        self._meta.append({'step': idx, 'kind': 'key', 'combo': combo, 'describe': describe})

    def record_scroll(self, direction: str, amount: int, describe: str = '', before_png: bytes | None = None) -> None:
        """With the screen before it, the scroll gets ``until`` if the next step's target came into view."""
        idx = self._next_index()
        self._actions.append({'scroll': {'direction': direction, 'amount': int(amount), 'description': describe}})
        self._last_scroll = (self._actions[-1]['scroll'], before_png) if before_png else None
        self._meta.append(
            {'step': idx, 'kind': 'scroll', 'direction': direction, 'amount': int(amount), 'describe': describe}
        )

    def record_wait(self, until_describe: str, *, timeout: float = 120.0) -> None:
        """Record a screen transition as a ``WaitUntilAction`` (OCR-text exists)."""
        idx = self._next_index()
        self._actions.append(
            {
                'wait_until': {
                    'condition': {'exists': {'text': until_describe}},
                    'timeout': timeout,
                    'description': f'wait until: {until_describe}',
                }
            }
        )
        self._meta.append({'step': idx, 'kind': 'wait', 'until_describe': until_describe})

    def record_idle(self, duration: float, describe: str = '') -> None:
        idx = self._next_index()
        self._actions.append({'idle': {'duration': float(duration), 'description': describe}})
        self._meta.append({'step': idx, 'kind': 'idle', 'duration': float(duration)})

    def record_test(self, name: str, description: str = '') -> None:
        """Append an ``ActionTestAction`` (``- test:``) that runs a named test here.

        The test must also be defined in the top-level ``tests:`` block (see
        :meth:`add_test`); this only marks the point in the action sequence at
        which it executes.
        """
        idx = self._next_index()
        test_action: dict[str, Any] = {'name': name}
        if description:
            test_action['description'] = description
        self._actions.append({'test': test_action})
        self._meta.append({'step': idx, 'kind': 'test', 'name': name, 'describe': description})

    # -- generated checks ---------------------------------------------------

    def _about(self) -> list[str]:
        """The names and texts of the last steps, the latest first."""
        words = [meta.get('text') or meta.get('describe') for meta in reversed(self._meta) if meta['kind'] in _NAMED]
        return [word for word in words if word][:2]

    def _check_target(self, check: Check, filename: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """The target for the playbook and what the sidecar says about it."""
        if check.crop:
            (self.img_dir / filename).write_bytes(check.crop.png)
            return {'image': filename}, {'image': filename, 'box': check.crop.box}
        return {'text': check.pattern, 'text_match': {'mode': 'regex'}}, {'text': check.pattern}

    async def attach_effect(
        self,
        before_png: bytes,
        after_png: bytes,
        confirm_png: bytes | None = None,
        *,
        timeout: float = _VERIFY_TIMEOUT,
        hovered: tuple[int, int] | None = None,
        search: ScreenSearch | None = None,
    ) -> bool:
        """Give the last recorded click/keyboard step a ``verify:`` from the screen it produced.

        A picture or a text that came up between ``before_png`` (the screen the step was recorded on) and
        ``after_png`` becomes ``verify: {exists: ...}``, so replay proves the step had the effect it
        had while recording. ``confirm_png`` (a frame a moment later) rules out regions still changing.
        ``hovered`` is where the pointer has gone since: a highlight there is no effect. With ``search``
        the check is known to fail before the step. Returns whether a verify was added.
        """
        if not self._actions or next(iter(self._actions[-1])) not in _VERIFIABLE:
            return False
        kind = next(iter(self._actions[-1]))
        body = self._actions[-1][kind]
        meta = self._meta[-1] if self._meta else {}
        if 'verify' in body:
            return False
        check = await choose_check(
            before_png, after_png, confirm_png, hovered=hovered, about=self._about(), search=search
        )
        if check.reason:
            meta['verify_skipped'] = check.reason
            log.debug('No generated verify for step %s: %s', meta.get('step'), check.reason)
            return False
        target, found = self._check_target(check, f'step_{meta.get("step", self._step):03d}_effect.png')
        body['verify'] = {'exists': target}
        body['verify_timeout'] = timeout if check.crop else max(timeout, _VERIFY_TEXT_TIMEOUT)
        meta.update({f'verify_{key}': value for key, value in found.items()}, verify_generated=True)
        return True

    @property
    def last_is_verified(self) -> bool:
        """Whether the last step has a check of its effect."""
        return bool(self._actions) and 'verify' in next(iter(self._actions[-1].values()))

    async def record_step_done(
        self,
        before_png: bytes,
        after_png: bytes,
        confirm_png: bytes | None = None,
        success: str = '',
        search: ScreenSearch | None = None,
    ) -> bool:
        """Mark a verified sub-goal boundary with a ``wait_until`` on the screen it reached.

        ``success`` is the planner's "done when ..." statement: it becomes the description,
        and the condition is something that came up over the sub-goal (a picture or a text), so a
        replay waits until the same state is reached. Returns whether a gate was added.
        """
        check = await choose_check(before_png, after_png, confirm_png, about=self._about(), search=search)
        idx = self._next_index()
        if check.reason:
            self._meta.append({'step': idx, 'kind': 'step_done', 'success': success, 'verify_skipped': check.reason})
            return False
        target, found = self._check_target(check, f'step_{idx:03d}_done.png')
        self._actions.append(
            {
                'wait_until': {
                    'condition': {'exists': target},
                    'timeout': _STEP_DONE_TIMEOUT,
                    'initial_delay': 0.0,
                    'check_interval': _LOOK_EVERY,
                    'description': f'step done: {success}'[:200],
                }
            }
        )
        self._meta.append({'step': idx, 'kind': 'step_done', 'success': success, **found})
        return True

    # -- variables & tests --------------------------------------------------

    def add_variable(self, name: str, value: Any) -> None:
        """Register a playbook ``variables:`` entry for the changing bits."""
        self._variables[name] = value

    def add_test(
        self,
        name: str,
        function: str,
        *,
        parameter: dict[str, Any] | None = None,
        description: str = '',
        expect_to_fail: bool = False,
        timeout: float = 120.0,
        run_here: bool = True,
    ) -> None:
        """Define a test in the top-level ``tests:`` block.

        When ``run_here`` is true (the default) a ``- test:`` action referencing
        it is appended at the current point so the deterministic replay runs it
        in sequence. Validation against the testfunction catalog is the caller's
        responsibility (the MCP server does it before calling this).
        """
        test_def: dict[str, Any] = {'name': name, 'function': function}
        if description:
            test_def['description'] = description
        if parameter:
            test_def['parameter'] = dict(parameter)
        if expect_to_fail:
            test_def['expect_to_fail'] = True
        if timeout != 120.0:
            test_def['timeout'] = timeout
        self._tests.append(test_def)
        if run_here:
            if self._actions and not {'test', 'idle'} & self._actions[-1].keys():
                self.record_idle(_PAUSE, 'a program may still be writing')
            self.record_test(name, description)

    # -- waits --------------------------------------------------------------

    def _pause_before_key(self) -> None:
        """Keys go to whatever has the focus: wait if nothing tells that the step before is done.

        Not after typed text, whose keys arrive in order.
        """
        if self._actions and _is_open(self._actions[-1]) and 'text' not in self._actions[-1].get('keyboard', {}):
            self.record_idle(_PAUSE, 'nothing shows that the step before is done')

    def _with_waits(self) -> list[dict[str, Any]]:
        """The actions, with how long the wait for each target takes at least."""
        actions = copy.deepcopy(self._actions)
        for i, meta in enumerate(self._meta[:-1]):
            if not str(meta.get('kind')).startswith('wait_before_'):
                continue
            gate, step = actions[i]['wait_until'], next(iter(actions[i + 1].values()))
            target = step.get('target') or step.get('src') or {}
            near = target.get('strategy')
            if near and 'ClosestToStrategy' in near:
                gate['condition']['exists']['strategy'] = copy.deepcopy(near)
            # A look-alike may be at the place already before the step in front has moved it there
            calm = not near and i > 0 and not _is_open(actions[i - 1])
            gate.update(initial_delay=0.0 if calm else _PAUSE, check_interval=_LOOK_EVERY)
        return actions

    # -- output -------------------------------------------------------------

    @property
    def action_count(self) -> int:
        return len(self._actions)

    def to_yaml(self) -> str:
        """Render the accumulated actions as playbook YAML text."""
        doc: dict[str, Any] = {'settings': self._settings}
        if self._variables:
            doc['variables'] = self._variables
        doc['actions'] = self._with_waits()
        if self._tests:
            doc['tests'] = self._tests
        header = f'# Generated by ADARE from {self._source}.\n'
        if self._goal:
            header += f'# Goal: {self._goal}\n'
        return header + yaml.safe_dump(doc, sort_keys=False, default_flow_style=False)

    def finalize(self) -> Path:
        """Write the playbook YAML and the sidecar metadata; return the path."""
        if not self._actions:
            raise PlaybookRecordingError('Refusing to write an empty playbook')
        self.playbook_path.write_text(self.to_yaml())
        self.meta_path.write_text(json.dumps({'goal': self._goal, 'steps': self._meta}, indent=2))
        log.info('Wrote playbook (%d actions) to %s', len(self._actions), self.playbook_path)
        return self.playbook_path
