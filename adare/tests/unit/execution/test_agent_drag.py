"""Drag and drop: the agent decides it, the recorder writes both ends as images, a replay finds them again."""

import asyncio
import base64
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from adare.backend.experiment.execution.simple_actions import SimpleActionsExecutor
from adare.backend.experiment.execution.target_resolution import TargetResolutionExecutor
from adare.backend.experiment.target_resolver import MCPTargetResolver, TargetMatch
from adare.backend.experiment.vlm.actions import parse_action
from adare.backend.experiment.vlm.agent import GuiAgent
from adare.backend.experiment.vlm.exceptions import VLMError
from adare.backend.experiment.vlm.mcp_server import GuiMcpServer
from adare.backend.experiment.vlm.recorder import PlaybookRecorder
from adare.backend.experiment.vlm.visual_log import annotate_click_png
from adare.types.playbook import DragAction, Offset, WaitUntilAction, parse_playbook

pytestmark = pytest.mark.unit


def _drawn_ui():
    path = Path(__file__).parents[4] / 'scripts' / 'drawn_ui.py'
    spec = importlib.util.spec_from_file_location('drawn_ui', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope='module')
def ui():
    return _drawn_ui().draw()


class Gui:
    """Executor that shows one picture and notes the drags."""

    def __init__(self, png, status='success'):
        self.image = {'data': base64.b64encode(png).decode()}
        self.status = status
        self.drags = []

    async def screenshot(self, region=None):
        return {'status': 'success', 'image': self.image}

    async def drag(self, *points):
        self.drags.append(points)
        return {'status': self.status, 'message': 'refused' if self.status == 'error' else ''}


class Model:
    def __init__(self, *replies):
        self.replies = list(replies)

    image_content = staticmethod(lambda b64: {'type': 'image_url', 'image_url': b64})
    text_content = staticmethod(lambda text: {'type': 'text', 'text': text})

    async def chat(self, messages, **_options):
        return json.dumps(self.replies.pop(0))


def _center(box):
    return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2


def test_both_ends_are_parsed_and_scaled():
    reply = {'action': 'drag', 'x': 100, 'y': 200, 'to_x': 500, 'to_y': 1000, 'describe': 'file'}
    action = parse_action(json.dumps(reply), screen_width=1920, screen_height=1080, coord_space='normalized_1000')
    assert (action.x, action.y) == (192, 216)
    assert action.to_x == 960 and action.to_y in (1079, 1080)


@pytest.mark.parametrize('end', [{}, {'to_x': 5}, {'to_x': 10, 'to_y': 20}])
def test_a_drag_without_a_different_end_is_refused(end):
    with pytest.raises(VLMError, match='drag'):
        parse_action(json.dumps({'action': 'drag', 'x': 10, 'y': 20, **end}), screen_width=1920, screen_height=1080)


def _agent_run(tmp_path, ui, gui):
    start, end = _center(ui.widgets['desktop icon 2']), _center(ui.widgets['pinned app 2'])
    drag = {'action': 'drag', 'x': start[0], 'y': start[1], 'to_x': end[0], 'to_y': end[1]}
    model = Model({**drag, 'describe': 'report file', 'to_describe': 'mail app'}, {'action': 'done'})
    recorder = PlaybookRecorder(tmp_path / 'playbook.yml')
    agent = GuiAgent(gui, model, 'goal', recorder=recorder, step_settle_seconds=0)
    agent.verify_settle_seconds = agent.verify_confirm_seconds = 0
    return start, end, agent, asyncio.run(agent.run())


def test_the_agent_drags_and_records_both_ends(tmp_path, ui):
    gui = Gui(ui.png())
    start, end, agent, result = _agent_run(tmp_path, ui, gui)
    assert result.success and gui.drags == [(*start, *end)]
    gate, drag = parse_playbook(result.playbook_path).actions
    assert isinstance(gate, WaitUntilAction) and isinstance(drag, DragAction)
    assert gate.condition.exists.image == drag.src.image != drag.dst.image
    assert drag.description == 'report file to mail app'
    assert all((tmp_path / 'img' / target.image).is_file() for target in (drag.src, drag.dst))
    # The model is told next time what it dragged where
    assert f'{start} -> {end} mail app' in agent._history[0]


def test_the_dev_tool_drags_and_records(tmp_path, ui):
    gui = Gui(ui.png())
    server = GuiMcpServer(executor=gui, resolver=None, catalog=[], base_dir=tmp_path)
    server.verify_settle_seconds = server.verify_confirm_seconds = 0
    server._recorder, server._recording = PlaybookRecorder(tmp_path / 'playbook.yml'), True
    assert asyncio.run(server.drag(36, 230, 900, 500, describe='file'))['status'] == 'success'
    assert asyncio.run(server.drag(5, 5, 5, 5))['status'] == 'error'
    assert gui.drags == [(36, 230, 900, 500)]
    assert [next(iter(action)) for action in server._recorder._actions] == ['wait_until', 'drag']


def test_the_picture_of_the_step_shows_the_drag(ui):
    reply = {'action': 'drag', 'x': 300, 'y': 300, 'to_x': 600, 'to_y': 300}
    action = parse_action(json.dumps(reply), screen_width=1920, screen_height=1080)
    assert action.where == '(300, 300) -> (600, 300)'
    assert annotate_click_png(ui.png(), action, 1) != ui.png()


class Resolver(MCPTargetResolver):
    """Finds the targets whose image is in *places*."""

    def __init__(self, folder, places):
        super().__init__(experiment_dir=folder)
        self.places = places

    async def resolve_target(self, target, *_args, **_options):
        x, y = self.places.get(target.image, (None, None))
        return (
            None if x is None else TargetMatch((x, y), 0.97, 'image', evidence={'similarity': 0.97, 'size': [64, 64]})
        )


def _execute(tmp_path, ui, places, status='success'):
    drag = parse_playbook(_agent_run(tmp_path, ui, Gui(ui.png()))[3].playbook_path).actions[1]
    places = {getattr(drag, side).image: point for side, point in places.items()}
    gui = Gui(ui.png(), status)
    resolution = TargetResolutionExecutor(None, Resolver(tmp_path, places), gui_executor=gui)
    executor = SimpleActionsExecutor(None, resolution)
    executor.gui_executor = gui
    drag.effect = 'none'
    drag.src.offset = None
    drag.dst.offset = Offset(0, 4)
    return gui.drags, asyncio.run(executor.execute_drag(drag))


def test_a_run_drags_between_the_places_it_found(tmp_path, ui):
    drags, result = _execute(tmp_path, ui, {'src': (40, 50), 'dst': (700, 800)})
    assert result.success and drags == [(40, 50, 700, 804)]
    assert result.data['source_match']['similarity'] == result.data['dest_match']['similarity'] == 0.97


@pytest.mark.parametrize('found', ['src', 'dst'])
def test_a_run_does_not_drag_if_one_end_is_missing(tmp_path, ui, found):
    drags, result = _execute(tmp_path, ui, {found: (40, 50)})
    assert not result.success and drags == []


def test_a_refused_drag_fails_the_step(tmp_path, ui):
    _, result = _execute(tmp_path, ui, {'src': (40, 50), 'dst': (700, 800)}, status='error')
    assert not result.success and result.message == 'refused'
