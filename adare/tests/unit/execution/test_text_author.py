"""Authoring a playbook from a text script: what counts as a success."""

import io
from types import SimpleNamespace

import pytest
from PIL import Image

from adare.backend.experiment.vlm.text_author import TextAuthorDriver

pytestmark = pytest.mark.unit


class Locator:
    """Finds only the elements it knows."""

    def __init__(self, *known):
        self.known = known

    def locate(self, _screenshot, describe):
        return [SimpleNamespace(center=(5, 5), box=(0, 0, 10, 10), label=describe)] if describe in self.known else []


def _driver(monkeypatch, *known, click_status='success'):
    clicks = []

    async def click(x, y, button):
        clicks.append((x, y, button))
        return {'status': click_status}

    async def keyboard(mode, value):
        return {'status': 'success'}

    driver = TextAuthorDriver(
        SimpleNamespace(click=click, keyboard=keyboard), locate_client=Locator(*known), step_settle_seconds=0
    )
    png = io.BytesIO()
    Image.new('RGB', (100, 100)).save(png, 'PNG')

    async def capture():
        return '', png.getvalue(), 100, 100

    monkeypatch.setattr(driver.agent, '_capture', capture)
    return driver, clicks


@pytest.mark.asyncio
@pytest.mark.parametrize('end', ['', '\ndone all set'])
async def test_a_skipped_click_is_no_success(monkeypatch, end):
    driver, clicks = _driver(monkeypatch, 'the Save button')
    result = await driver.run_script('click the Save button\nclick the missing icon\ntype hello' + end)
    assert len(clicks) == 1
    assert [step.result_status for step in result.steps] == ['success', 'skipped', 'success']
    assert not result.success
    assert "1 step(s) were not carried out: step 2 click 'the missing icon' (skipped)" in result.reason


@pytest.mark.asyncio
async def test_a_failed_click_is_no_success(monkeypatch):
    driver, _ = _driver(monkeypatch, 'the Save button', click_status='error')
    result = await driver.run_script('click the Save button')
    assert not result.success and '(error)' in result.reason


@pytest.mark.asyncio
async def test_a_script_that_was_carried_out(monkeypatch):
    driver, _ = _driver(monkeypatch, 'the Save button')
    result = await driver.run_script('# comment\nclick the Save button\nnote fine\nclick @7,8 there\ndone all set')
    assert (result.success, result.reason, result.summary) == (True, 'authored (done)', 'all set')
