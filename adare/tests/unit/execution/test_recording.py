"""A person's session becomes a playbook: inputs -> gestures -> targets, checks and criteria."""

import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
import yaml
from click.testing import CliRunner

from adare.backend.experiment.vlm.effect_choice import ScreenSearch
from adare.backend.recording import capture
from adare.backend.recording.capture import Recording, RecordingError, SessionRecorder
from adare.backend.recording.convert import _Converter, convert, nearest_text
from adare.backend.recording.criteria import assess
from adare.backend.recording.inputs import GestureReader, read_event
from adare.core.dto.devmode import DevRecordingConvertRequest, DevSessionRecordRequest
from adare.services.devmode import recording as service
from adare.services.devmode.recording import RecordingMixin
from adare.types.playbook import parse_playbook

pytestmark = pytest.mark.unit

sys.path.insert(0, str(Path(__file__).parents[4] / 'scripts'))
from drawn_guest import Guest, Person, open_a_case  # noqa: E402

# --- inputs -> gestures ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('line', 'expected'),
    [
        # As QEMU 10.2 writes them
        ('2026-12-27T17:04:04.294676Z input_event_abs con -1, axis x, value 0xccc', ('x', '', 0xCCC)),
        ('2026-12-27T17:04:04.294676Z input_event_btn con -1, button wheel-down, down 1', ('button', 'wheel-down', 1)),
        ('input_event_key_qcode con -1, key qcode meta_l, down 0', ('key', 'meta_l', 0)),
        ('77@1798391044.5:input_event_key_number con 0, key number 0x30 [b], down 1', ('key', 'b', 1)),
        ('2026-12-27T17:04:04.294676Z qemu-system-x86_64: terminating on signal 15', None),
    ],
)
def test_trace_lines(line, expected):
    event = read_event(line, now=5.0)
    assert (event and (event.kind, event.name, event.value)) == expected
    if event:
        assert event.at == {'2': 1798391044.294676, 'i': 5.0, '7': 1798391044.5}[line[0]]


def _gestures(*inputs):
    """From (seconds, 'x y') pointer positions, (seconds, '+button') and (seconds, '-key') events."""
    reader = GestureReader()
    for at, what in inputs:
        names = {'+': 1, '-': 0}
        if what[0] in names:
            name, down = what[1:], names[what[0]]
            kind = f'btn con 0, button {name}' if name in BUTTONS else f'key_qcode con 0, key qcode {name}'
            lines = [f'{kind}, down {down}']
        else:
            lines = [f'abs con 0, axis {a}, value {int(v):#x}' for a, v in zip('xy', what.split(), strict=True)]
        reader.feed(read_event(f'input_event_{line}', at) for line in lines)
    return reader.gestures


BUTTONS = ('left', 'right', 'middle', 'wheel-up', 'wheel-down')


def _tap(at, *names):
    return [(at, f'+{name}') for name in names] + [(at, f'-{name}') for name in reversed(names)]


def _summary(gestures):
    return [(g.kind, g.text or g.button) for g in gestures]


def test_two_quick_clicks_are_a_double_click():
    quick = _gestures((0, '100 100'), *_tap(1, 'left'), *_tap(1.3, 'left'), *_tap(3, 'left'))
    assert [g.kind for g in quick] == ['double', 'click']


def test_a_drag_has_two_ends_and_a_shaky_click_is_no_drag():
    drag, click = _gestures((0, '3276 3276'), (1, '+left'), (2, '29490 3276'), (3, '-left'),
                            (4, '+left'), (4.1, '29500 3280'), (4.2, '-left'))  # fmt: skip
    assert (drag.kind, round(drag.point[0], 2), round(drag.to[0], 2)) == ('drag', 0.1, 0.9)
    assert click.kind == 'click'


def test_text_keys_and_corrected_typos():
    found = _gestures(*_tap(0, 'meta_l'), *_tap(1, 'shift', 'h'), *_tap(1, 'i'), *_tap(1, 'x'), *_tap(1, 'backspace'),
                      *_tap(1, 'shift', '1'), *_tap(1, 'spc'), *_tap(1, 'kp_4'), *_tap(2, 'ret'), *_tap(3, 'ctrl', 'shift', 's'),
                      *_tap(4, 'caps_lock'), *_tap(4, 'a'), *_tap(4, 'backspace'), *_tap(4, 'backspace'))  # fmt: skip
    assert _summary(found) == [
        ('key', 'super'),
        ('type', 'Hi! 4'),
        ('key', 'enter'),
        ('key', 'ctrl+shift+s'),
        ('key', 'backspace'),  # there was no text left to correct
    ]


def test_wheel_steps_are_one_scroll():
    found = _gestures(*_tap(0, 'wheel-down'), *_tap(0.2, 'wheel-down'), *_tap(0.4, 'wheel-up'), *_tap(9, 'wheel-up'))
    assert [(g.text, g.amount) for g in found] == [('down', 2), ('up', 1), ('up', 1)]


def test_what_a_playbook_cannot_do_is_noted():
    held, middle = _gestures((0, '+ctrl'), *_tap(1, 'left'), (2, '-ctrl'), *_tap(3, 'middle'))
    assert 'ctrl was held' in held.notes[0] and 'middle' in middle.notes[0]


# --- recording -> playbook ------------------------------------------------------------------------


@pytest.fixture(scope='module')
def session(tmp_path_factory):
    folder = tmp_path_factory.mktemp('session')
    guest = Guest()
    open_a_case(guest, folder / 'recording')
    assert guest.saved == 'Case 7' and guest.dropped
    done = asyncio.run(convert(Recording.load(folder / 'recording'), folder / 'p.yml', goal='open a case'))
    return SimpleNamespace(folder=folder, guest=guest, done=done, actions=parse_playbook(done.playbook).actions)


def _kinds(actions):
    return [type(action).__name__.removesuffix('Action') for action in actions]


def test_the_steps_of_the_session(session):
    assert _kinds(session.actions) == [
        *('WaitUntil', 'Drag', 'WaitUntil', 'Click', 'WaitUntil', 'Click', 'Idle', 'Keyboard', 'WaitUntil',
          'Click'),
    ]  # fmt: skip
    assert session.actions[7].text == 'Case 7'
    assert session.done.notes == [] and session.done.steps == 10
    assert '# Goal: open a case' in session.done.playbook.read_text()


def test_targets_show_no_highlight(session):
    """The recording has the button lit up when it is clicked; a replay looks for it before it points there."""
    image = cv2.imread(str(session.folder / 'img' / session.actions[3].target.image))
    screen = Guest().render(0)
    assert cv2.matchTemplate(screen, image, cv2.TM_CCOEFF_NORMED).max() > 0.999


def test_the_second_click_on_a_place_shows_what_the_first_one_did(tmp_path):
    """The first click selects a row: before it, the row looked like its neighbors do now."""
    person = Person(Guest(), tmp_path / 'recording')
    person.click('OK')
    person.wait(1)
    person.click('OK')
    recording = Recording.load(person.finish())
    first, second = [g for g in recording.reader.gestures if g.kind == 'click']
    converter = _Converter(recording, None, ScreenSearch())
    before = converter.untouched(first.point, first.started)
    assert converter._pointer_away(first.point, before.finished, before)
    assert (
        converter.untouched(second.point, second.started)
        == recording.screens[converter._index(second.started)]
        != before
    )


def test_pauses_become_checks_with_time_to_spare(session):
    opened = session.actions[3]
    assert opened.verify.exists.image and 6 <= opened.verify_timeout <= 9  # it took 2 seconds
    # The dialog as it was when it had loaded, not the progress bar
    image = cv2.imread(str(session.folder / 'img' / opened.verify.exists.image))
    ready = Guest(opened=0.0, dropped=True).render(5.0)
    assert cv2.matchTemplate(ready, image, cv2.TM_CCOEFF_NORMED).max() > 0.99


def test_a_highlight_elsewhere_is_no_effect(tmp_path):
    person = Person(Guest(), tmp_path / 'recording')
    person.click('desktop icon 4')  # does nothing
    person.wait(1)
    person.move(*person._point('Cancel'))
    person.key('ret')
    done = asyncio.run(convert(Recording.load(person.finish()), tmp_path / 'p.yml'))
    assert parse_playbook(done.playbook).actions[1].verify is None


def test_names_come_from_the_text_on_the_target(tmp_path, session):
    async def read(png):
        height, width = cv2.imdecode(np.frombuffer(png, np.uint8), 0).shape
        return [{'text': 'Report', 'x': width // 2, 'y': height // 2, 'confidence': 0.99}]

    done = asyncio.run(
        convert(Recording.load(session.folder / 'recording'), tmp_path / 'p.yml', search=ScreenSearch(read))
    )
    actions = parse_playbook(done.playbook).actions
    assert actions[1].description == 'Report to Report' and actions[3].description == 'Report'


def test_a_scroll_away_from_the_last_click_is_noted(tmp_path):
    person = Person(Guest(), tmp_path / 'recording')
    person.click('OK')
    person.move(500, 300)
    person.button(True, 'wheel-down')
    done = asyncio.run(convert(Recording.load(person.finish()), tmp_path / 'p.yml'))
    assert len(done.notes) == 1 and 'not at (500, 300)' in done.notes[0]


@pytest.mark.parametrize('missing', ['inputs.log', 'screens', 'gestures'])
def test_an_unusable_recording_is_an_error(tmp_path, missing):
    person = Person(Guest(), tmp_path / 'recording')
    folder = person.finish()
    if missing == 'inputs.log':
        (folder / missing).unlink()
    elif missing == 'screens':
        for screen in (folder / missing).iterdir():
            screen.unlink()
    result = RecordingMixin().convert_recording(DevRecordingConvertRequest(folder, tmp_path / 'p.yml'))
    assert result.error.code == 'RECORDING_FAILED' and not (tmp_path / 'p.yml').exists()


# --- criteria ---------------------------------------------------------------------------------------


def test_criteria_of_the_session(session):
    playbook = yaml.safe_load(session.done.playbook.read_text())
    answers = [criterion.answer for criterion in assess(playbook, replays=(3, 3))]
    assert answers == ['partly', 'yes', 'partly', 'partly', 'yes']  # it dropped the icon on an empty place


CLICK = {'click': {'target': {'image': 'a.png'}, 'verify': {'exists': {'image': 'b.png'}}}}


@pytest.mark.parametrize(
    ('actions', 'more', 'replays', 'answers'),
    [
        ([CLICK], {'tests': [{}]}, (2, 2), ['yes'] * 5),
        ([CLICK], {}, None, ['yes', 'yes', 'yes', 'partly', 'no']),
        ([CLICK], {}, (1, 3), ['yes', 'yes', 'yes', 'partly', 'no']),
        ([CLICK], {}, (1, 1), ['yes', 'yes', 'yes', 'partly', 'partly']),
        ([{'click': {'target': {'position': [1, 2]}}}, {'idle': {'duration': 3}}], {}, None,
         ['partly', 'partly', 'no', 'no', 'no']),
    ],
)  # fmt: skip
def test_criteria(actions, more, replays, answers):
    assert [criterion.answer for criterion in assess({'actions': actions, **more}, replays=replays)] == answers


# --- capture ----------------------------------------------------------------------------------------


class Vm:
    """Answers like QEMU: writes screenshots and traces the inputs into the log file it is told."""

    vm_name = 'drawn'

    def __init__(self, traces=True):
        self.traces, self.shade, self.log = traces, 40, None

    async def _send_qmp_command(self, command):
        line = command['arguments']['command-line']
        self.log = Path(line.split('"')[1]) if '"' in line else None
        return {'return': ''}

    async def enable_input_tracing(self):
        return self.traces

    async def disable_input_tracing(self):
        self.traces = False
        return True

    async def send_qmp_screenshot(self, path):
        cv2.imwrite(path, np.full((90, 160, 3), self.shade, np.uint8))
        return True, None

    def trace(self, *lines):
        with self.log.open('a') as file:
            file.writelines(f'input_event_{line}\n' for line in lines)


def test_capture_keeps_changed_screens_and_reports_steps(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, '_INTERVAL', 0.02)
    vm, seen = Vm(), []

    async def record():
        recorder = SessionRecorder(vm, tmp_path / 'recording', seen.append)
        await recorder.start()
        for key in ('ret', 'tab', 'esc'):
            vm.shade += 60
            await asyncio.sleep(0.1)
            vm.trace(f'key_qcode con 0, key qcode {key}, down 1', f'key_qcode con 0, key qcode {key}, down 0')
            await asyncio.sleep(0.1)
        return await recorder.stop()

    recording = asyncio.run(record())
    assert _summary(recording.reader.gestures) == [('key', 'enter'), ('key', 'tab'), ('key', 'esc')]
    assert _summary(seen) == [('key', 'enter'), ('key', 'tab')]  # the last one is only known at the end
    assert len(recording.screens) == 4
    assert not (recording.folder / '.screen.ppm').exists() and vm.log is None


def test_a_video_does_not_fill_the_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, '_KEPT_BETWEEN_INPUTS', 3)

    async def record():
        vm = Vm()
        recorder = SessionRecorder(vm, tmp_path / 'recording')
        (recorder.folder / 'screens').mkdir(parents=True)
        for shade in range(0, 250, 30):
            vm.shade = shade
            await recorder._look()

    asyncio.run(record())
    kept = [int(cv2.imread(str(path))[0, 0, 0]) for path in sorted((tmp_path / 'recording/screens').iterdir())]
    assert kept == [0, 210, 240]


def test_a_vm_without_tracing_is_an_error(tmp_path):
    with pytest.raises(RecordingError, match='trace'):
        asyncio.run(SessionRecorder(Vm(traces=False), tmp_path / 'recording').start())


# --- service and command ----------------------------------------------------------------------------


def _service(vm, running=True):
    async def restore(_session_id):
        return SimpleNamespace(
            is_running=running, experiment_ctx=SimpleNamespace(vm=vm, hypervisor_type='qemu', mcp_server=None)
        )

    mixin = RecordingMixin()
    mixin._manager = SimpleNamespace(get_or_restore_session=restore)
    return mixin


def test_ctrl_c_ends_the_recording_and_writes_the_playbook(tmp_path):
    vm = Vm()

    def work():
        vm.trace('key_qcode con 0, key qcode ret, down 1')
        os.kill(os.getpid(), signal.SIGINT)

    result = _service(vm).record_session(DevSessionRecordRequest('s', tmp_path / 'p.yml', on_ready=work))
    assert result.success and result.data.steps == 1
    assert _kinds(parse_playbook(result.data.playbook).actions) == ['Keyboard']


def test_a_stopped_session_cannot_be_recorded(tmp_path):
    result = _service(Vm(), running=False).record_session(DevSessionRecordRequest('s', tmp_path / 'p.yml'))
    assert 'not running' in result.error.message


def test_recordings_are_never_overwritten(tmp_path):
    first = service._new_folder(tmp_path / 'p.yml')
    first.mkdir()
    assert (first.name, service._new_folder(tmp_path / 'p.yml').name) == ('p_recording', 'p_recording_2')


def test_the_nearest_text_names_a_place():
    texts = [
        {'text': 'Save', 'x': 130, 'y': 50, 'confidence': 0.99},
        {'text': 'noise', 'x': 120, 'y': 48, 'confidence': 0.3},
        {'text': 'Cancel', 'x': 200, 'y': 48, 'confidence': 0.99},
    ]
    assert nearest_text(texts, (120, 48)) == 'Save'
    assert nearest_text(texts[1:2], (120, 48)) is None


def test_the_command_converts_a_recording(tmp_path, session):
    from adare.run import cli

    out = tmp_path / 'again.yml'
    result = CliRunner().invoke(cli, ['dev', 'record', '--from', str(session.folder / 'recording'), '-o', str(out)])
    assert result.exit_code == 0, result.output
    assert '✓ Steps wait for the screen' in result.output and len(parse_playbook(out).actions) == 10
    assert json.loads(out.with_suffix('.meta.json').read_text())['steps']
