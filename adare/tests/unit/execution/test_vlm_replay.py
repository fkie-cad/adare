"""Replay of a recorded playbook with and without self-heal by the vision model.

The playbook comes from the real recorder and runs through the real ActionExecutor; the CV
server is a real in-process FastMCP server, the VM's GUI and the model are fakes.
"""

import base64
import io

import pytest
from fastmcp import FastMCP
from PIL import Image

from adare.backend.experiment.execution import gui_executor_factory
from adare.backend.experiment.vlm import recorder as recorder_module
from adare.backend.experiment.vlm import replay
from adare.backend.experiment.vlm.exceptions import VLMError
from adare.backend.experiment.vlm.recorder import PlaybookRecorder
from adare.types.playbook import WaitUntilAction, parse_playbook

pytestmark = pytest.mark.unit


def _png(shade=30) -> bytes:
    buf = io.BytesIO()
    Image.effect_noise((640, 480), shade).convert('RGB').save(buf, format='PNG')
    return buf.getvalue()


class _Gui:
    def __init__(self):
        self.clicks = []

    async def screenshot(self, region=None):
        return {'status': 'success', 'image': {'data': base64.b64encode(_png()).decode(), 'format': 'png'}}

    async def click(self, x, y, button_type='left'):
        self.clicks.append((x, y, button_type))
        return {'status': 'success'}

    async def keyboard(self, action_type, value):
        return {'status': 'success'}


class _Client:
    def __init__(self, reply='{"x": 100, "y": 120}'):
        self.reply = reply

    text_content = image_content = staticmethod(lambda value: {'value': value})

    async def chat(self, messages, **_):
        return self.reply


@pytest.fixture
def replayed(tmp_path, monkeypatch):
    """Replay a recorded click (and more); ``found`` tells whether its image is on the screen."""
    gui = _Gui()
    monkeypatch.setattr(gui_executor_factory, 'create_gui_executor', lambda *_a, **_k: gui)
    monkeypatch.setattr(recorder_module, '_CLICK_WAIT_TIMEOUT', 0.2)

    def parse_without_delays(path):
        playbook = parse_playbook(path)
        for action in playbook.actions:
            if isinstance(action, WaitUntilAction):
                action.initial_delay = 0
        return playbook

    monkeypatch.setattr(replay, 'parse_playbook', parse_without_delays)

    async def run(found, record=None, **options):
        recorder = PlaybookRecorder(tmp_path / 'p.play.yaml', goal='install')
        (record or (lambda r: r.record_click(_png(), 300, 200, 'Next button')))(recorder)
        path = recorder.finalize()
        server = FastMCP('cv')

        @server.tool
        def find_icon(
            icon_base64: str, screenshot_base64: str, offset_x: int = 0, offset_y: int = 0, threshold: float = 0.7
        ) -> dict:
            return {'locations': [[300, 200]], 'similarities': [0.99]} if found else {'locations': []}

        @server.tool
        def find_text(
            text: str,
            screenshot_base64: str,
            offset_x: int = 0,
            offset_y: int = 0,
            format: str = 'json',
            match_mode: str = 'substring',
        ) -> dict:
            return {'locations': []}

        result = await replay.run_playbook(None, path, mcp_gui_url=server, **options)
        return result, gui

    return run


@pytest.mark.asyncio
async def test_a_recorded_click_replays_without_the_model(replayed):
    result, gui = await replayed(found=True)
    assert result.success and result.healed == []
    assert gui.clicks == [(300, 200, 'left')]


@pytest.mark.asyncio
async def test_a_healed_click_makes_up_for_its_gate(replayed, tmp_path):
    crop_before = None

    def record(recorder):
        nonlocal crop_before
        recorder.record_click(_png(), 300, 200, 'Next button')
        crop_before = next(recorder.img_dir.iterdir()).read_bytes()

    result, gui = await replayed(found=False, record=record, heal=True, client=_Client())
    assert gui.clicks == [(100, 120, 'left')]
    assert result.healed == [1]
    assert result.success, result.failures
    assert next((tmp_path / 'img').iterdir()).read_bytes() != crop_before


@pytest.mark.asyncio
async def test_nothing_runs_after_a_failed_step(replayed):
    def record(recorder):
        recorder.record_wait('the partitioning screen', timeout=0.2)
        recorder.record_click(_png(), 300, 200, 'Next button')

    result, gui = await replayed(found=False, record=record, heal=True, client=_Client())
    assert not result.success and [failure['index'] for failure in result.failures] == [0]
    assert (result.executed, result.total) == (1, 3) and gui.clicks == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('options', 'failed'),
    [({}, [0]), ({'heal': True, 'client': _Client('no idea')}, [0, 1])],
    ids=['no heal', 'not located'],
)
async def test_a_click_that_is_not_healed_fails(replayed, options, failed):
    result, gui = await replayed(found=False, **options)
    assert [failure['index'] for failure in result.failures] == failed
    assert gui.clicks == []


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', ['{"x": 50.5, "y": 60}', '{"x": "50.5", "y": "60"}', '{"x": [50, 60]}'])
async def test_locate_reads_the_ways_models_write_a_point(reply):
    assert await replay._locate(_Client(reply), 'Next', '', 'shot', 640, 480, 'absolute') == (50, 60)


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', ['{"x": "left", "y": 1}', '{"y": 1}', '{"x": null, "y": 1}'])
async def test_locate_reports_an_unusable_point(reply):
    with pytest.raises(VLMError, match='x/y'):
        await replay._locate(_Client(reply), 'Next', '', 'shot', 640, 480, 'absolute')
