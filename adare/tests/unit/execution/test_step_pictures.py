"""Small pictures of GUI steps: what is on them, where the input went, and how much they may take."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import cv2
import numpy as np
import pytest

from adare.backend.experiment.execution.base import ActionResult
from adare.backend.experiment.execution.simple_actions import SimpleActionsExecutor
from adare.backend.experiment.execution.step_pictures import VIEW, StepPictures, pictures_wanted
from adare.types.playbook import ClickAction, ClickVerify, KeyboardAction, Target

pytestmark = pytest.mark.unit

W, H = 1280, 800


def screen(*boxes):
    image = np.full((H, W, 3), 60, dtype=np.uint8)
    for x, y, w, h in boxes:
        image[y : y + h, x : x + w] = 255
    return image


def png(image) -> str:
    return base64.b64encode(cv2.imencode('.png', image)[1].tobytes()).decode()


def stored(run_dir, picture):
    return cv2.imread(str(run_dir / picture['path']))


@pytest.fixture
def pictures(tmp_path):
    return StepPictures(tmp_path / 'reporting')


@pytest.mark.parametrize('point', [(640, 400), (0, 0), (W - 1, H - 1), (30, 790)])
def test_the_point_is_where_the_input_went(pictures, tmp_path, point):
    x, y = point
    before = screen()
    before[max(0, y - 6) : y + 7, max(0, x - 6) : x + 7] = (0, 0, 255)
    picture = pictures.add(before, screen(), [point])
    image, (px, py) = stored(tmp_path, picture), picture['points'][0]
    assert image.shape[:2] == (VIEW[1], VIEW[0] * 2) and picture['view'] == list(VIEW)
    assert image[py, px][2] > 200 and image[py, px][0] < 60  # red before
    assert image[py, px + VIEW[0]][2] < 100  # and grey after


def test_a_drag_shows_both_ends_in_one_view(pictures, tmp_path):
    before = screen((90, 90, 20, 20), (1190, 690, 20, 20))
    picture = pictures.add(before, screen(), [(100, 100), (1200, 700)])
    image = stored(tmp_path, picture)
    assert all(image[y, x].min() > 180 for x, y in picture['points'])
    assert picture['view'][0] <= VIEW[0] and picture['view'][1] <= VIEW[1]


def test_without_a_point_it_shows_what_changed(pictures, tmp_path):
    picture = pictures.add(screen(), screen((900, 100, 200, 40)), [])
    image = stored(tmp_path, picture)
    assert picture['points'] == [] and (image[:, VIEW[0] :] > 200).any() and not (image[:, : VIEW[0]] > 200).any()
    assert pictures.add(screen(), screen(), []) is None


def test_a_new_resolution_leaves_only_the_view_before(pictures, tmp_path):
    picture = pictures.add(screen(), np.zeros((600, 800, 3), dtype=np.uint8), [(640, 400)])
    assert picture['after'] is False and stored(tmp_path, picture).shape[1] == VIEW[0]


def test_equal_pictures_are_stored_once_and_the_limit_holds(tmp_path):
    rng = np.random.default_rng(1)
    noise = [rng.integers(0, 255, (H, W, 3), dtype=np.uint8) for _ in range(6)]
    first = StepPictures(tmp_path / 'reporting')
    paths = {first.add(noise[0], noise[0], [(600, 400)])['path'] for _ in range(5)}
    assert len(paths) == 1
    size = sum(f.stat().st_size for f in (tmp_path / 'reporting/steps').iterdir())
    # A later executor in the same folder (dev session) counts what is there
    second = StepPictures(tmp_path / 'reporting', max_bytes=int(size * 2.5))
    assert [bool(second.add(frame, frame, [(600, 400)])) for frame in noise] == [True, True, False, False, False, False]
    assert sum(f.stat().st_size for f in (tmp_path / 'reporting/steps').iterdir()) <= size * 2.5


def test_a_full_disk_does_not_fail_the_step(tmp_path):
    (tmp_path / 'reporting').write_text('a file where the folder should be')
    assert StepPictures(tmp_path / 'reporting').add(screen(), screen(), [(1, 1)]) is None


def test_switching_it_off(monkeypatch):
    assert pictures_wanted(None) and pictures_wanted(SimpleNamespace(forensic_logging=True))
    assert not pictures_wanted(SimpleNamespace(forensic_logging=False))
    monkeypatch.setenv('ADARE_STEP_PICTURES', 'off')
    assert not pictures_wanted(None)


class Resolution:
    """Finds every target at (600, 400) on the next frame, like TargetResolutionExecutor."""

    def __init__(self, frames, run_dir):
        self.frames = [png(frame) for frame in frames]
        self.screenshots_dir = run_dir / 'reporting' / 'screenshots'
        self.resolution_frame = self.last_screenshot_base64 = None

    async def capture_frame(self):
        return self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]

    async def execute_action_with_steps(self, action, handler, *args, **kwargs):
        self.resolution_frame = self.last_screenshot_base64 = await self.capture_frame()
        await handler(600, 400)
        return ActionResult(success=True, coordinates=(600, 400), data={})


def executor(frames, run_dir, effect_check='warn'):
    settings = SimpleNamespace(effect_check=effect_check, forensic_logging=True)
    found = SimpleActionsExecutor(
        websocket_client=AsyncMock(),
        target_resolution_executor=Resolution(frames, run_dir),
        playbook=SimpleNamespace(settings=settings),
    )
    found.effect_probe.settle_timeout = 0
    found.gui_executor = AsyncMock()
    found.gui_executor.keyboard = AsyncMock(return_value={'status': 'success'})
    return found


@pytest.mark.asyncio
async def test_a_click_gets_a_picture(tmp_path):
    run = executor([screen(), screen((580, 380, 40, 40))], tmp_path)
    result = await run.execute_click(ClickAction(target=Target(text='OK')))
    picture = result.data['picture']
    x, y = picture['points'][0]
    image = stored(tmp_path, picture)
    assert result.data['effect'] == 'changed'
    assert image[y, x].max() < 100 and image[y, x + picture['view'][0]].min() > 200


@pytest.mark.asyncio
@pytest.mark.parametrize('holds', [True, False])
async def test_a_click_with_verify_gets_the_last_attempt(tmp_path, holds):
    run = executor([screen(), screen((0, 0, 9, 9))], tmp_path)

    async def check(*args):
        run.target_resolution.last_screenshot_base64 = png(screen((580, 380, 40, 40)))
        return holds

    run._verify_holds = check
    action = ClickAction(target=Target(text='OK'), verify=ClickVerify(exists=Target(text='Saved')), retries=1)
    result = await run.execute_click(action)
    picture = result.data['picture']
    x, y = picture['points'][0]
    assert result.success is holds and result.data['click_attempts'] == (1 if holds else 2)
    assert stored(tmp_path, picture)[y, x + picture['view'][0]].min() > 200


@pytest.mark.asyncio
async def test_typing_shows_the_text_field_that_changed(tmp_path):
    run = executor([screen(), screen((300, 300, 300, 30))], tmp_path)
    result = await run.execute_keyboard(KeyboardAction(text='hello'))
    assert result.data['picture']['points'] == []


@pytest.mark.asyncio
async def test_no_effect_check_means_no_picture(tmp_path):
    run = executor([screen()], tmp_path, effect_check='off')
    result = await run.execute_click(ClickAction(target=Target(text='OK')))
    assert result.success and 'picture' not in result.data and not (tmp_path / 'reporting').exists()
