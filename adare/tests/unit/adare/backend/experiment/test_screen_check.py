"""Before the playbook starts the guest's display must be on."""

import asyncio
import base64
import io
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from adare.backend.experiment import screen_check
from adare.backend.experiment.screen_check import (
    DisplayNotActiveError,
    display_is_off,
    ensure_display_active,
    needs_screen,
)
from adare.types.playbook import ClickAction, CommandAction, KeyboardAction, LoopAction

SIZE = (1920, 1080)


def display_off():
    image = Image.new('RGB', SIZE)
    ImageDraw.Draw(image).text(
        (SIZE[0] // 2, SIZE[1] // 2), 'Display output is not active.', (170, 170, 170), anchor='mm'
    )
    return image


def console():
    image = Image.new('RGB', SIZE)
    ImageDraw.Draw(image).text((0, 0), 'Ubuntu 24.04 LTS tty1\n\nlogin:', (170, 170, 170))
    return image


def desktop():
    image = Image.new('RGB', SIZE, (60, 20, 60))
    ImageDraw.Draw(image).rectangle((0, 0, 1920, 30), (20, 20, 20))
    return image


def dark_desktop():
    image = Image.new('RGB', SIZE)
    ImageDraw.Draw(image).rectangle((500, 300, 1420, 780), (90, 90, 90))
    return image


@pytest.mark.parametrize(
    ('image', 'off'),
    [
        (display_off(), True),
        (console(), False),
        (desktop(), False),
        (dark_desktop(), False),
        (Image.new('RGB', SIZE), False),
    ],
    ids=['off', 'text console', 'desktop', 'centred window on black', 'entirely black'],
)
def test_only_the_placeholder_counts_as_off(image, off):
    assert display_is_off(image) is off


class Guest:
    """Shows ``frames`` one after the other and stays at the last one."""

    def __init__(self, *frames):
        self.frames, self.keys = list(frames), []

    async def screenshot(self):
        frame = self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]
        if frame is None:
            return {'status': 'error', 'message': 'no screendump'}
        buffer = io.BytesIO()
        frame.save(buffer, format='PNG')
        return {'status': 'success', 'image': {'data': base64.b64encode(buffer.getvalue()).decode()}}

    async def keyboard(self, action, key):
        self.keys.append((action, key))


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(screen_check, '_POLL_SECONDS', 0.0)


def test_an_active_display_is_left_alone():
    guest = Guest(desktop())
    asyncio.run(ensure_display_active(guest, 'guest'))
    assert guest.keys == []


def test_a_sleeping_display_is_woken():
    guest = Guest(display_off(), display_off(), desktop())
    asyncio.run(ensure_display_active(guest, 'guest'))
    assert guest.keys == [('press', 'shift')] * 2


def test_a_display_that_stays_off_stops_the_run():
    with pytest.raises(DisplayNotActiveError, match='playbook was not started'):
        asyncio.run(ensure_display_active(Guest(display_off()), 'guest', timeout=0.05))


def test_a_failed_capture_is_no_verdict():
    asyncio.run(ensure_display_active(Guest(None), 'guest'))


def _playbook(actions, tests=()):
    return SimpleNamespace(actions=actions, tests=[SimpleNamespace(function=f) for f in tests])


def test_only_playbooks_that_use_the_screen_are_checked():
    command = CommandAction(command='ls')

    assert not needs_screen(None)
    assert not needs_screen(_playbook([command], ['standard.file_exists']))
    assert needs_screen(_playbook([command], ['visual.exists']))
    assert needs_screen(_playbook([command, ClickAction.__new__(ClickAction)]))
    nested = LoopAction.__new__(LoopAction)
    object.__setattr__(nested, 'actions', [ClickAction.__new__(ClickAction)])
    assert needs_screen(_playbook([nested]))
    assert needs_screen(_playbook([KeyboardAction(key='a')]))
