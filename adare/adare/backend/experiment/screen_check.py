"""Make sure the guest's display is on before the playbook starts.

Now and then a guest comes up without an active display (seen with six VMs booting at
once). Every screenshot then shows QEMU's placeholder "Display output is not active"
and the run fails minutes later at the first thing it looks for. The check runs right
before the playbook: it wakes the display with a harmless key and waits. When the
display stays off the run ends there, before it did anything, so it can be repeated.
"""

import asyncio
import base64
import io
import logging
import time

from PIL import Image

from adare.backend.experiment.exceptions import ExperimentException

log = logging.getLogger(__name__)

WAIT_SECONDS = 20.0  # a sleeping display answers within seconds; one that never came up stays off
_POLL_SECONDS = 1.5
_WAKE_KEY = 'shift'


class DisplayNotActiveError(ExperimentException):
    """The guest's display stayed off, so nothing on screen can be searched or clicked."""


def display_is_off(image: Image.Image) -> bool:
    """True for QEMU's placeholder: one short line of text in the middle of a black screen.

    A text console is mostly black as well, but its text starts at the top left.
    """
    gray = image.convert('L')
    box = gray.point(lambda value: 255 if value > 40 else 0).getbbox()
    if box is None:
        return False  # entirely black: can also be a guest that shows nothing yet
    left, top, right, bottom = box
    width, height = gray.size
    centred = (
        abs((left + right) / 2 - width / 2) < width * 0.03 and abs((top + bottom) / 2 - height / 2) < height * 0.05
    )
    return centred and bottom - top < height * 0.06 and right - left < width * 0.6


def needs_screen(playbook) -> bool:
    """True if the playbook looks at the screen or uses mouse or keyboard."""
    from adare.types.playbook import (
        ClickAction,
        DragAction,
        GotoAction,
        KeyboardAction,
        ScreenshotAction,
        ScrollAction,
        WaitUntilAction,
    )
    from adare.types.playbook_validators import iter_actions

    if playbook is None:
        return False
    screen_actions = (
        ClickAction,
        DragAction,
        GotoAction,
        KeyboardAction,
        ScreenshotAction,
        ScrollAction,
        WaitUntilAction,
    )
    if any(isinstance(action, screen_actions) for action in iter_actions(playbook.actions or [])):
        return True
    return any(
        str(getattr(test, 'function', '')).startswith('visual.') for test in getattr(playbook, 'tests', None) or []
    )


async def _screen(executor) -> Image.Image | None:
    result = await executor.screenshot()
    data = (result.get('image') or {}).get('data') if result.get('status') == 'success' else None
    if not data:
        return None
    try:
        return Image.open(io.BytesIO(base64.b64decode(data)))
    except (OSError, ValueError) as e:
        log.debug(f"Unreadable screenshot in the display check: {e}")
        return None


async def ensure_display_active(executor, name: str, stop_event=None, timeout: float = WAIT_SECONDS) -> None:
    """Wake the guest's display if it is off; raise :class:`DisplayNotActiveError` if it stays off.

    ``executor`` is the host GUI executor of the guest. A failed capture is no verdict: the
    playbook reports it itself.
    """
    deadline = time.monotonic() + timeout
    woken = False
    while not (stop_event and stop_event.is_set()):
        image = await _screen(executor)
        if image is None or not display_is_off(image):
            if woken:
                log.info(f"The display of {name} is active again")
            return
        if time.monotonic() >= deadline:
            raise DisplayNotActiveError(
                log,
                f"The display of {name} is off (\"Display output is not active\") and did not come on "
                f"within {timeout:g} s. The playbook was not started.",
                possible_solutions=[
                    'Run it again: this happens now and then when many VMs boot at once',
                    'Check that the guest logs in to a desktop and that its screen blanking is off',
                ],
            )
        if not woken:
            log.warning(f"The display of {name} is off, waking it")
            woken = True
        await executor.keyboard('press', _WAKE_KEY)
        await asyncio.sleep(_POLL_SECONDS)
