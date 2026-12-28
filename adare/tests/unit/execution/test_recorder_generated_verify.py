"""The recorder derives ``verify:`` / step-done gates from the screens before and after a step."""

import asyncio

import cv2
import numpy as np
import pytest
import yaml

from adare.backend.experiment.vlm.effect_verify import effect_crops
from adare.backend.experiment.vlm.recorder import PlaybookRecorder
from adare.types.playbook import parse_playbook

pytestmark = pytest.mark.unit

W, H = 1280, 800


def derive_effect_crop(*screens):
    effect = effect_crops(*screens)
    return (effect.crops[0] if effect.crops else None), effect.reason


def png(*rects, noise=None) -> bytes:
    img = np.full((H, W, 3), 60, dtype=np.uint8)
    for x, y, w, h in rects:
        img[y : y + h, x : x + w] = 255
        img[y + 10 : y + 20, x + 10 : x + w - 10] = 0  # some structure inside
    if noise:
        x, y, w, h = noise
        img[y : y + h, x : x + w] = 128
    ok, buf = cv2.imencode('.png', img)
    assert ok
    return buf.tobytes()


DIALOG = (500, 300, 260, 140)
CLOCK = (W - 90, H - 30, 80, 24)


def test_crop_of_the_region_that_appeared():
    crop, reason = derive_effect_crop(png(), png(DIALOG), png(DIALOG))
    assert reason is None
    left, top, right, bottom = crop.box
    assert left >= 495 and top <= 310 and right <= 765 and bottom >= 320  # the part with something to see
    assert cv2.imdecode(np.frombuffer(crop.png, np.uint8), 0).std() > 10


def test_what_has_gone_leaves_nothing_to_look_for():
    crop, reason = derive_effect_crop(png(DIALOG), png(), png())
    assert crop is None and 'gone' in reason


def test_new_content_is_better_than_the_larger_empty_place():
    """A list gives way to a single row: the row is the effect, not the white below it."""
    row = (100, 100, 200, 40)
    crop, _ = derive_effect_crop(png((100, 200, 900, 60), (100, 300, 900, 60)), png(row), png(row))
    left, top, right, bottom = crop.box
    assert left >= 95 and top >= 95 and right <= 305 and bottom <= 145


def test_what_was_there_before_proves_nothing():
    first, second = (100, 100, 200, 40), (100, 300, 200, 40)
    crop, reason = derive_effect_crop(png(first), png(first, second), png(first, second))
    assert crop is None and 'before' in reason


def test_no_crop_when_only_the_clock_changed():
    crop, reason = derive_effect_crop(png(), png(CLOCK), png(CLOCK))
    assert crop is None and 'edges' in reason


def test_no_crop_when_region_is_still_changing():
    crop, reason = derive_effect_crop(png(), png(DIALOG), png(DIALOG, noise=(520, 340, 200, 60)))
    assert crop is None and 'still changing' in reason


def test_large_change_is_capped():
    crop, _ = derive_effect_crop(png(), png((100, 100, 1000, 600)), None)
    left, top, right, bottom = crop.box
    assert right - left <= 480 and bottom - top <= 320


def test_recorder_adds_verify_to_the_click(tmp_path):
    rec = PlaybookRecorder(tmp_path / 'p.yml')
    before = png()
    rec.record_click(before, 620, 360, 'open dialog')
    assert asyncio.run(rec.attach_effect(before, png(DIALOG), png(DIALOG)))
    rec.record_key('ctrl+s', 'save')
    assert not asyncio.run(rec.attach_effect(png(DIALOG), png(DIALOG), png(DIALOG)))  # nothing changed
    path = rec.finalize()

    doc = yaml.safe_load(path.read_text())
    click = doc['actions'][1]['click']
    assert click['verify']['exists']['image'].endswith('_effect.png')
    assert (tmp_path / 'img' / click['verify']['exists']['image']).is_file()
    assert 'verify' not in doc['actions'][2]['keyboard']
    assert parse_playbook(path).actions[1].verify.exists.image == click['verify']['exists']['image']


def test_only_a_step_without_a_check_is_given_time(tmp_path):
    rec = PlaybookRecorder(tmp_path / 'p.yml')
    screens = png(), png(DIALOG), png(DIALOG)
    rec.record_click(png(), 620, 360, 'open')
    asyncio.run(rec.attach_effect(*screens))
    rec.record_key('f2')  # the dialog is there
    rec.record_type('name')  # nothing shows that f2 has done its work
    rec.record_key('enter')  # keys arrive in order
    asyncio.run(rec.attach_effect(*screens))
    rec.record_click(png(DIALOG), 520, 312, 'dialog')
    rec.record_click(png(DIALOG), 520, 312, 'dialog')
    rec.add_test('one', 'standard.file_exists', parameter={'dst': '/a'})
    rec.add_test('two', 'standard.file_exists', parameter={'dst': '/b'})
    playbook = parse_playbook(rec.finalize())
    kinds = [type(action).__name__.removesuffix('Action') for action in playbook.actions]
    assert kinds == [
        *('WaitUntil', 'Click', 'Keyboard', 'Idle', 'Keyboard', 'Keyboard', 'WaitUntil', 'Click', 'WaitUntil'),
        *('Click', 'Idle', 'ActionTest', 'ActionTest'),
    ]
    gates = [action for action in playbook.actions if type(action).__name__ == 'WaitUntilAction']
    assert [gate.initial_delay for gate in gates] == [2.5, 0.0, 2.5]  # the first step, after a check, after none
    assert playbook.settings.idle == 0.5 and len(rec._meta) == len(kinds)


def test_recorder_step_done_gate(tmp_path):
    rec = PlaybookRecorder(tmp_path / 'p.yml')
    rec.record_key('super', 'menu')
    assert asyncio.run(rec.record_step_done(png(), png(DIALOG), png(DIALOG), 'done when the dialog is open'))
    gate = rec._actions[-1]['wait_until']
    assert gate['condition']['exists']['image'].endswith('_done.png')
    assert gate['description'] == 'step done: done when the dialog is open'


def test_rollback_drops_generated_checks(tmp_path):
    rec = PlaybookRecorder(tmp_path / 'p.yml')
    mark = rec.mark()
    rec.record_click(png(), 620, 360, 'x')
    asyncio.run(rec.attach_effect(png(), png(DIALOG), png(DIALOG)))
    rec.rollback(mark)
    assert rec.action_count == 0
