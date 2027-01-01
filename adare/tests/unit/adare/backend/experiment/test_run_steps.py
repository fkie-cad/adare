"""The report of a run: events put together as playbook steps, and how they are shown."""

import json
from datetime import datetime, timedelta

import cv2
import numpy as np
import pytest
from click.testing import CliRunner

from adare.backend.experiment.event_manager import EventManager
from adare.backend.experiment.execution.base import ActionResult
from adare.backend.experiment.forensic_reporter import ForensicReporter
from adare.backend.experiment.run_steps import all_steps, build_steps
from adare.database.models.project_models import ActionEvent, Result, TestEvent
from adare.frontend.run_report import as_html, as_text, title
from adare.types.playbook import ClickAction, CommandAction, KeyboardAction, Target, WaitCondition, WaitUntilAction
from adare.types.step_actions import FindAction
from adarelib.constants import StatusEnum

pytestmark = pytest.mark.unit

START = datetime(2027, 1, 1, 9, 0)


class Recorder:
    """Writes the events of steps the way a run does."""

    def __init__(self):
        self.events, self.manager = [], EventManager()

    def _store(self, event, group, parent=None, success=None, seconds=None):
        kind = event.get_event_type().value
        at = START + timedelta(seconds=len(self.events))
        fields = dict(id=str(len(self.events)), event_type_specific=kind, event_group_id=group, timestamp=at)
        data = json.dumps(event.to_dict(), default=str)
        self.events.append(
            ActionEvent(**fields, parent_group_id=parent, success=success, execution_time=seconds, action_data=data)
        )

    def step(self, action, index, group, *, parent=None, success=True, coordinates=None, search=None, **data):
        self._store(self.manager.create_action_start_event(action, index, group), group, parent)
        if search is not None:
            found = search.pop('found', True)
            info = {
                'image': search.pop('image', 'ok.png'),
                'strategy': search.pop('strategy', 'BestConfidenceStrategy'),
            }
            result = ActionResult(success=found, coordinates=(30, 40) if found else None, data={'match': search})
            event = self.manager.create_action_complete_event(FindAction('finding', info), -1, f'f{group}', result)
            self._store(event, f'f{group}', group, found, 0.2)
        result = ActionResult(success=success, message='went wrong', coordinates=coordinates, data=data)
        event = self.manager.create_action_complete_event(action, index, group, result)
        self._store(event, group, parent, success, 1.5)


def click(description=''):
    return ClickAction(target=Target(image='ok.png'), description=description)


MATCH = {'similarity': 0.97, 'found_by': 'canny', 'candidates': 1}


def test_one_step_per_playbook_action():
    run = Recorder()
    run.step(click('confirm'), 0, 'a', coordinates=(30, 40), effect='changed', search={**MATCH})
    run.step(KeyboardAction(text='hello'), 1, 'b', text='hello')
    first, second = build_steps(run.events)
    assert (first.number, first.kind, first.description, first.seconds) == ('1', 'click', 'confirm', 1.5)
    assert first.ok and first.effect == 'changed' and first.index == 0 and not first.remarks()
    assert [(s.target, s.found, list(s.coordinates)) for s in first.searches] == [('ok.png', True, [30, 40])]
    assert (second.number, second.what) == ('2', 'hello')


def test_steps_inside_a_loop_are_below_it():
    run = Recorder()
    run.step(click('loop'), 0, 'loop')
    run.step(click('inner'), 0, 'x', parent='loop')
    run.step(click('inner'), 0, 'y', parent='loop')
    assert [step.number for step in all_steps(build_steps(run.events))] == ['1', '1.1', '1.2']


@pytest.mark.parametrize(
    ('search', 'data', 'remark'),
    [
        ({**MATCH, 'equal_copies': 3}, {}, 'ok.png was on the screen 3 times, the top left one was used'),
        ({**MATCH, 'candidates': 2, 'runner_up': 0.96}, {}, 'another place was almost as similar (96% instead of 97%)'),
        ({**MATCH, 'similarity': 0.7}, {}, 'only 70% similar to ok.png'),
        ({**MATCH}, {'effect': 'unchanged'}, 'nothing changed on the screen'),
        ({**MATCH}, {'effect': 'verified', 'click_attempts': 2}, 'needed 2 clicks'),
    ],
)
def test_what_somebody_should_look_at(search, data, remark):
    run = Recorder()
    run.step(click(), 0, 'a', search=search, **data)
    (step,) = build_steps(run.events)
    assert step.ok and step.remarks() == [remark]
    assert f'! {remark}' in as_text('run', [step], only_remarks=True)


def test_a_chosen_strategy_makes_a_close_second_normal():
    run = Recorder()
    run.step(click(), 0, 'a', search={**MATCH, 'strategy': 'TopLeftStrategy', 'candidates': 2, 'runner_up': 0.97})
    (step,) = build_steps(run.events)
    assert step.remarks() == [] and 'chosen by TopLeft' in as_text('run', [step])


def test_a_waiting_step_says_what_it_waited_for():
    run = Recorder()
    run.step(WaitUntilAction(condition=WaitCondition(exists=Target(text='Saved')), timeout=5), 0, 'a')
    run.step(CommandAction(command='ls /tmp'), 1, 'b')
    waiting, command = build_steps(run.events)
    assert title(waiting) == 'wait until Saved'
    assert command.what == 'ls /tmp' and not command.description


def test_an_equal_text_elsewhere_is_named():
    run = Recorder()
    twice = {'similarity': 0.9996, 'candidates': 2, 'runner_up': 0.9998, 'text': 'Documents'}
    run.step(click(), 0, 'a', search={**twice, 'image': 'Documents', 'strategy': 'ExactTextStrategy'})
    (step,) = build_steps(run.events)
    assert step.remarks() == ['Documents may be on the screen several times, the top left one was used']


def test_failed_and_unfinished_steps_are_not_hidden():
    run = Recorder()
    run.step(click(), 0, 'a', success=False, search={'found': False})
    run.step(click(), 1, 'b')
    del run.events[-1]  # the run was stopped here
    failed, unfinished = build_steps(run.events)
    assert (failed.result, unfinished.result) == ('failed', 'unfinished')
    text = as_text('run', [failed, unfinished], only_remarks=True)
    assert 'ok.png: not found' in text and 'went wrong' in text and '2 not successful' in text


def test_a_test_shows_its_status_and_what_it_saw():
    fields = dict(event_group_id='t', timestamp=START)
    result = Result(status_id=StatusEnum.FAILED.value, details=json.dumps(['expected 3 files, found 2']))
    events = [
        TestEvent(id='1', event_type_specific='test_start', **fields),
        TestEvent(id='2', event_type_specific='test_complete', success=False, result=result, **fields),
    ]
    (step,) = build_steps(events)
    assert step.result == 'FAILED' and not step.ok and step.details == ['expected 3 files, found 2']


def test_html_has_the_picture_and_the_place_inside(tmp_path):
    (tmp_path / 'reporting/steps').mkdir(parents=True)
    (tmp_path / 'reporting/steps/a.webp').write_bytes(b'picture')
    picture = {'path': 'reporting/steps/a.webp', 'view': [480, 300], 'points': [[240, 150]], 'after': True}
    run = Recorder()
    run.step(click('<script>alert(1)</script>'), 0, 'a', picture=picture, search={**MATCH})
    page = as_html('run', 'sub', build_steps(run.events), tmp_path)
    assert 'data:image/webp;base64,cGljdHVyZQ==' in page
    assert page.count('<i style=') == 2 and 'left:25.00%;top:50.00%' in page and 'left:75.00%;top:50.00%' in page
    assert '<script>' not in page


def test_html_never_reads_outside_the_run_folder(tmp_path):
    (tmp_path / 'secret').write_bytes(b'secret')
    (tmp_path / 'run').mkdir()
    picture = {'path': '../secret', 'view': [480, 300], 'points': [], 'after': True}
    run = Recorder()
    run.step(click(), 0, 'a', picture=picture)
    assert 'base64' not in as_html('run', '', build_steps(run.events), tmp_path / 'run')


def test_html_shows_the_screen_of_a_failed_step(tmp_path):
    (tmp_path / 'reporting/failure').mkdir(parents=True)
    cv2.imwrite(str(tmp_path / 'reporting/failure/a02_last_search.png'), np.zeros((1080, 1920, 3), np.uint8))
    run = Recorder()
    run.step(click(), 0, 'a')
    near_miss = {'location': [960, 270], 'similarity': 0.81}
    run.step(click(), 1, 'b', success=False, search={'found': False, 'near_miss': near_miss})
    page = as_html('run', '', build_steps(run.events), tmp_path)
    assert page.count('the screen at that moment') == 1
    assert 'most similar (81%) is the place at (960, 270)' in page and 'left:50.00%;top:25.00%' in page


def test_the_forensic_log_tells_start_from_end_and_uses_milliseconds():
    run = Recorder()
    run.step(click('confirm'), 0, 'a', search={**MATCH})
    start, search, end = (ForensicReporter()._process_event_to_action(event, i) for i, event in enumerate(run.events))
    assert start['result'] == 'started' and start['result_details']['message'].endswith('started')
    assert end['result'] == 'success' and end['result_details']['execution_time_ms'] == 1500
    assert end['description'] == 'confirm' and search['target']['strategy'] == 'BestConfidenceStrategy'


def test_the_command(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from adare.run import cli
    from adare.services.show_service import ShowService

    run = Recorder()
    run.step(click('confirm'), 0, 'a', search={**MATCH})
    detail = SimpleNamespace(
        ulid='R1',
        experiment_name='demo',
        environment_name='env',
        result_status=StatusEnum.SUCCESS,
        status='',
        start_time=START,
    )
    ok = lambda data: lambda self, *args, **kwargs: SimpleNamespace(success=True, data=data, warnings=[])  # noqa: E731
    monkeypatch.setattr(ShowService, 'get_run', ok(detail))
    monkeypatch.setattr(ShowService, 'get_run_steps', ok(build_steps(run.events)))
    monkeypatch.setattr(ShowService, 'get_run_files', ok({'run_dir': str(tmp_path)}))

    text = CliRunner().invoke(cli, ['runs', 'report', 'R1'])
    assert text.exit_code == 0 and text.stdout.splitlines()[:2] == [
        'demo on env: SUCCESS',
        '1 steps, 0 not successful, 0 to look at',
    ]
    assert '         ok.png: found at (30, 40), 97% similar' in text.stdout.splitlines()
    data = json.loads(CliRunner().invoke(cli, ['runs', 'report', 'R1', '--json']).stdout)
    assert data['run'] == 'R1' and data['steps'][0]['searches'][0]['match']['similarity'] == 0.97
    page = tmp_path / 'run.html'
    assert CliRunner().invoke(cli, ['runs', 'report', 'R1', '--html', str(page)]).exit_code == 0
    assert 'confirm' in page.read_text(encoding='utf-8')


def test_steps_are_read_from_the_database_of_the_run_only():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from adare.backend.experiment.run_steps import load_steps
    from adare.database.models.project_models import Event

    engine = create_engine('sqlite://')
    Event.metadata.create_all(engine)
    with Session(engine) as session:
        for number, run_id in enumerate(('R1', 'R2')):
            run = Recorder()
            run.step(click(f'step of {run_id}'), 0, f'g{number}', search={**MATCH})
            for event in run.events:
                event.id, event.experiment_run_id, event.event_type = f'{run_id}{event.id}', run_id, 'action_event'
            session.add_all(run.events)
        session.commit()
        (step,) = load_steps(session, 'R2')
    assert step.description == 'step of R2' and step.ok and step.searches[0].found
