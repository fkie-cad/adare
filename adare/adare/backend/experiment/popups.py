"""The ``popups:`` rules of a playbook: close a window that may appear at any time.

They are looked for only when a step does not find its target, so a run without a pop-up
searches nothing extra. After a rule has run, the step searches again.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

import attrs

from adare.backend.experiment.target_resolver import TargetResolutionError
from adare.types.playbook import PopupRule, WaitUntilAction

if TYPE_CHECKING:
    from adare.backend.experiment.action_executor import ActionExecutor, ActionResult

log = logging.getLogger(__name__)

#: A waiting step looks for pop-ups at most this often (seconds)
LOOK_INTERVAL = 10.0
#: For the window to be gone from the screen (seconds)
_CLOSING_TIME = 1.0


class Popups:
    """Runs the rules of the playbook that ``executor`` runs."""

    def __init__(self, executor: ActionExecutor):
        self.executor = executor
        self.variable_resolver: Any = None  # set with each action
        self.closed: list[str] = []  # what the current step had to close
        self._uses: dict[int, int] = {}
        self._active = False
        self._last_look = float('-inf')

    @property
    def rules(self) -> list[PopupRule]:
        return getattr(self.executor.playbook, 'popups', None) or []

    def begin_step(self, variable_resolver: Any) -> None:
        if not self._active:
            self.variable_resolver = variable_resolver
            self.closed = []

    def report(self, result: ActionResult | None) -> None:
        """Note in the result of the step which rules had to run for it."""
        if self.closed and not self._active and result:
            result.data = {**(result.data or {}), 'popups': self.closed}

    async def close(self, waiting: bool = False) -> bool:
        """Close the pop-ups that a rule knows; whether there was one, and the step should search again.

        ``waiting``: the step asks again and again, so look only every ``LOOK_INTERVAL`` seconds.
        """
        if self._active or not self.rules or (waiting and time.monotonic() - self._last_look < LOOK_INTERVAL):
            return False
        self._active = True  # the steps of a rule do not look for pop-ups
        searched = self.executor.target_resolution.last_target  # what the evidence of a failure shows
        try:
            return await self._close()
        finally:
            self._last_look = time.monotonic()
            self._active = False
            self.executor.target_resolution.last_target = searched

    async def _close(self) -> bool:
        screenshot = await self.executor.target_resolution.capture_frame()
        if not screenshot:
            return False
        for number, rule in enumerate(self.rules, 1):
            if self._uses.get(number, 0) >= rule.max or not await self._appears(rule, screenshot):
                continue
            self._uses[number] = self._uses.get(number, 0) + 1
            label = f'popups rule {number} ({rule.when.label})'
            log.warning(f'{label}: closing it, {self._uses[number]} of at most {rule.max} times')
            await self._run(rule, number, label)
            self.closed.append(label)
            await asyncio.sleep(_CLOSING_TIME)
            return True
        return False

    async def _appears(self, rule: PopupRule, screenshot: str) -> bool:
        wait = WaitUntilAction(condition=rule.when)
        if self.variable_resolver:
            wait = self.variable_resolver.resolve_action_variables(wait, self.executor.execution_context)
        try:
            return await self.executor.flow_control._evaluate_wait_condition(wait.condition, screenshot)
        except TargetResolutionError as e:
            log.warning(f'popups: could not look for {rule.when.label}: {e}')
            return False

    async def _run(self, rule: PopupRule, number: int, label: str) -> None:
        machine = self.executor.current_machine
        prefix = self.executor.target_resolution.current_action_prefix
        try:
            for i, step in enumerate(rule.actions, 1):
                if machine is not None and getattr(step, 'machine', machine) is None:
                    step = attrs.evolve(step, machine=machine)  # the pop-up is where the step is
                result = await self.executor.execute_action(
                    step, variable_resolver=self.variable_resolver, action_context=f'popup{number}_{i}'
                )
                if not result.success:
                    log.error(f'{label}: step {i} failed: {result.message}')
                    return
        finally:
            self.executor.bind_machine(machine)
            self.executor.target_resolution.current_action_prefix = prefix
