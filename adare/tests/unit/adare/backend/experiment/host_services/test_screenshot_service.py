"""ScreenshotService against the real client class, so that a method it calls must exist there."""

from unittest.mock import create_autospec

import pytest

from adare.backend.experiment.execution.qemu_host_gui_executor import QEMUHostGUIExecutor
from adare.backend.experiment.host_services.screenshot_service import ScreenshotService
from adare.backend.experiment.websocket_client import AdareVMClient

pytestmark = pytest.mark.unit

SHOT = {'image': {'data': 'cG5n', 'format': 'png'}, 'offset': {'x': 5, 'y': 6}}
ERROR = {'status': 'error', 'message': 'GUI automation disabled'}


@pytest.fixture
def client():
    client = create_autospec(AdareVMClient, instance=True)
    client.screenshot.return_value = SHOT
    client.screenshot_window.return_value = [SHOT]
    return client


@pytest.mark.asyncio
async def test_screen_region_and_window(client):
    service = ScreenshotService(client)
    assert await service.take() == SHOT
    assert await service.take_region(1, 2, 3, 4) == SHOT
    client.screenshot.assert_awaited_with(1, 2, 3, 4)
    assert await service.take(window='Editor') == SHOT
    client.screenshot_window.assert_awaited_with('Editor')
    assert await service.take_all_windows('Editor') == [SHOT]


@pytest.mark.asyncio
async def test_an_unknown_window_is_named(client):
    client.screenshot_window.return_value = []
    with pytest.raises(ValueError, match='Nope'):
        await ScreenshotService(client).take(window='Nope')


@pytest.mark.asyncio
@pytest.mark.parametrize('window_answer', [ERROR, [ERROR]])
async def test_an_error_of_the_agent_is_not_an_image(client, window_answer):
    client.screenshot.return_value = ERROR
    client.screenshot_window.return_value = window_answer
    for shot in (ScreenshotService(client).take(), ScreenshotService(client).take(window='Editor')):
        with pytest.raises(RuntimeError, match='GUI automation disabled'):
            await shot


@pytest.mark.asyncio
async def test_host_gui_mode_never_asks_the_agent(client):
    """The agent refuses every screenshot in host GUI mode; the screen comes from QEMU, without an offset."""
    client.screenshot.return_value = client.screenshot_window.return_value = ERROR
    host = create_autospec(QEMUHostGUIExecutor, instance=True)
    host.screenshot.return_value = {'status': 'success', 'image': SHOT['image']}
    service = ScreenshotService(client, host)

    screen, region = await service.take(), await service.take_region(1, 2, 3, 4)
    assert screen['image'] == SHOT['image'] and screen['offset'] == {'x': 0, 'y': 0}
    assert region['offset'] == {'x': 1, 'y': 2}
    host.screenshot.assert_awaited_with({'x': 1, 'y': 2, 'width': 3, 'height': 4})
    with pytest.raises(RuntimeError, match='needs the agent GUI mode'):
        await service.take(window='Editor')
    client.screenshot.assert_not_awaited()
    client.screenshot_window.assert_not_awaited()
