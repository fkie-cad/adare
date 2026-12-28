"""Turn a recording into a playbook that finds its targets and waits by itself.

A person's session goes through the recorder that the GUI agent uses, so both give the same kind of
playbook. The recording adds what only a person's session has:

* The target is cut from the screen before the pointer came near: a highlight, a tooltip or the
  pointer itself would not be there in a replay.
* A pause becomes a check of what appeared in it, with time to spare. Time to think is dropped.
* Typed text is one step, without corrected typos.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

from adare.backend.experiment.vlm.effect_choice import ScreenSearch
from adare.backend.experiment.vlm.recorder import PlaybookRecorder

from . import files
from .capture import Recording, RecordingError, Screen
from .inputs import Gesture, Point

log = logging.getLogger(__name__)

#: The pointer is away from a place if it is further than this (pixels): menu rows are wide but low
_AWAY_X, _AWAY_Y = 240, 40
#: Two clicks this close (pixels) are on the same thing
_SAME_POINT = 16
#: Around a place, for "is this still the same picture" and for reading its name
_LOOK_X, _LOOK_Y = 120, 48
#: Correlation of the edges of the same thing with and without a highlight
_SAME = 0.5
#: A replay may take this many times as long as the recording
_PATIENCE = 3
_MIN_WAIT, _MAX_WAIT = 5.0, 600.0
_GATE_WAIT = 30.0
#: A screen is settled if it did not change for this long (seconds)
_SETTLED = 0.4
#: A shorter pause in front of a changing screen needs no fixed wait
_MIN_PAUSE = 2.5


@dataclass
class Converted:
    """The playbook and what a replay of it cannot repeat."""

    playbook: Path
    steps: int
    notes: list[str] = field(default_factory=list)


@lru_cache(maxsize=12)
def _gray(path: Path) -> np.ndarray:
    image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise RecordingError(f'unreadable screen {path}')
    return image


def _edges(image: np.ndarray) -> np.ndarray:
    gray = image.astype(np.float32)
    return cv2.magnitude(cv2.Sobel(gray, cv2.CV_32F, 1, 0), cv2.Sobel(gray, cv2.CV_32F, 0, 1))


def _patient(took: float, least: float) -> float:
    """How long a replay may wait for what took *took* seconds in the recording."""
    return float(min(_MAX_WAIT, max(least, math.ceil(_PATIENCE * took))))


class _Converter:
    def __init__(self, recording: Recording, recorder: PlaybookRecorder, search: ScreenSearch) -> None:
        self.recording = recording
        self.recorder = recorder
        self.read_texts = search.read_texts
        self.search = search
        self.notes: list[str] = []
        self.wait = _GATE_WAIT  # for the target of the next step

    # -- the screens ---------------------------------------------------------

    def _index(self, at: float) -> int:
        """Of the screen that was shown at that time."""
        screens = self.recording.screens
        return max((i for i, screen in enumerate(screens) if screen.finished <= at), default=0)

    def _pixel(self, point: Point, screen: Screen) -> tuple[int, int]:
        height, width = _gray(screen.path).shape
        return min(width - 1, round(point[0] * width)), min(height - 1, round(point[1] * height))

    def _pointer_away(self, place: Point, at: float, screen: Screen) -> bool:
        pointer = self.recording.reader.pointer(at)
        if pointer is None:
            return True
        (x, y), (px, py) = self._pixel(place, screen), self._pixel(pointer, screen)
        return abs(x - px) > _AWAY_X or abs(y - py) > _AWAY_Y

    def _around(self, place: Point, screen: Screen) -> np.ndarray:
        x, y = self._pixel(place, screen)
        image = _gray(screen.path)
        return image[max(0, y - _LOOK_Y) : y + _LOOK_Y, max(0, x - _LOOK_X) : x + _LOOK_X]

    def _same_place(self, place: Point, a: Screen, b: Screen) -> bool:
        """Do both show the same thing there? Only edges count, a highlight changes the colors."""
        one, two = self._around(place, a), self._around(place, b)
        if one.shape != two.shape:
            return False
        first, second = _edges(one), _edges(two)
        if min(first.std(), second.std()) < 1:
            return bool(np.array_equal(one, two))
        return float(np.corrcoef(first.ravel(), second.ravel())[0, 1]) >= _SAME

    def untouched(self, place: Point, at: float) -> Screen:
        """The screen before *at* that shows the place without the pointer near it.

        If the step before was at the same place, a replay has the pointer there too, and the place may have
        changed: a selected row looks more like its neighbors before than like itself.
        """
        screens = self.recording.screens
        index = self._index(at)
        pressed = best = screens[index]
        earlier = [g for g in self.recording.reader.gestures if g.ended < at and g.kind in _POINTED]
        if earlier and math.dist(self._pixel(place, pressed), self._pixel(earlier[-1].to, pressed)) <= _SAME_POINT:
            return pressed
        for screen in reversed(screens[: index + 1]):
            if not self._same_place(place, screen, pressed):
                break
            best = screen
            if self._pointer_away(place, screen.finished, screen):
                break
        return best

    # -- the steps -----------------------------------------------------------

    async def convert(self) -> None:
        gestures = self.recording.reader.gestures
        for i, gesture in enumerate(gestures):
            following = gestures[i + 1] if i + 1 < len(gestures) else None
            await self._add(gesture)
            step = self.recorder.action_count
            self.notes += [f'Step {step}: {note}' for note in gesture.notes]
            await self._settle(gesture, following)
        if not self.recorder.last_is_verified:
            first, last = (self.recording.screens[i].path.read_bytes() for i in (0, -1))
            await self.recorder.record_step_done(first, last, success='end of the recording', search=self.search)
        if kept := files.load(self.recording.folder):
            for test in files.file_tests(kept[1]):
                self.recorder.add_test(**test)

    async def _add(self, gesture: Gesture) -> None:
        if gesture.kind in ('click', 'double', 'drag'):
            screen = self.untouched(gesture.point, gesture.started)
            png = screen.path.read_bytes()
            place = self._pixel(gesture.point, screen)
            name = await self._name(gesture.point, screen)
            if gesture.kind == 'drag':
                end = self._pixel(gesture.to, screen)
                self.recorder.record_drag(png, place, end, name, await self._name(gesture.to, screen), wait=self.wait)
            else:
                button = 'right' if gesture.button == 'right' else 'left'
                double = gesture.kind == 'double'
                self.recorder.record_click(png, *place, name, button=button, double=double, wait=self.wait)
            if not await self.recorder.settle_targets(png, self.search):
                step = self.recorder.action_count
                self.notes.append(f'Step {step}: a replay may not find {name}: a search of its picture ends elsewhere')
        elif gesture.kind == 'scroll':
            before = self.recording.screens[self._index(gesture.started)].path.read_bytes()
            self.recorder.record_scroll(gesture.text, gesture.amount, f'scroll {gesture.text}', before)
            self._check_scroll(gesture)
        elif gesture.kind == 'type':
            self.recorder.record_type(gesture.text, 'type text')
        else:
            self.recorder.record_key(gesture.text, f'press {gesture.text}')
        self.wait = _GATE_WAIT

    def _check_scroll(self, gesture: Gesture) -> None:
        """A playbook scrolls where the last click left the pointer."""
        before = [g for g in self.recording.reader.gestures if g.ended < gesture.started and g.kind in _POINTED]
        screen = self.recording.screens[self._index(gesture.started)]
        x, y = self._pixel(gesture.point, screen)
        if before:
            cx, cy = self._pixel(before[-1].to, screen)
        if not before or max(abs(x - cx), abs(y - cy)) > _AWAY_X:
            step = self.recorder.action_count
            self.notes.append(f'Step {step}: scrolls where the last click was, not at ({x}, {y}); click there first')

    async def _name(self, place: Point, screen: Screen) -> str:
        x, y = self._pixel(place, screen)
        image = _gray(screen.path)
        padded = cv2.copyMakeBorder(image, _LOOK_Y, _LOOK_Y, _LOOK_X, _LOOK_X, cv2.BORDER_REPLICATE)
        ok, picture = cv2.imencode('.png', padded[y : y + 2 * _LOOK_Y, x : x + 2 * _LOOK_X])  # the place is its center
        texts = await self.read_texts(picture.tobytes()) if self.read_texts and ok else []
        return nearest_text(texts, (_LOOK_X, _LOOK_Y)) or f'place at ({x}, {y})'

    async def _settle(self, gesture: Gesture, following: Gesture | None) -> None:
        """Check what the step did to the screen, instead of waiting as long as the person did."""
        screens = self.recording.screens
        until = following.started if following else self.recording.ended
        before, now = self._index(gesture.started), self._index(until)
        moved = self.recording.reader.pointer(until)
        if following and following.kind in _POINTED:
            # Not the screen on which the next target is highlighted already
            calm = screens.index(self.untouched(following.point, until))
            if calm > before and screens[calm].finished > gesture.ended:
                now, moved = calm, self.recording.reader.pointer(screens[calm].finished)
        if now == before:
            return
        after = screens[now]
        took = max(0.0, after.finished - gesture.ended)
        self.wait = _patient(took, _GATE_WAIT)
        next_change = screens[now + 1].started if now + 1 < len(screens) else until
        confirm = None
        if next_change - after.finished < _SETTLED and screens[now - 1].started > gesture.ended:
            confirm = screens[now - 1].path.read_bytes()
        hovered = moved if moved != self.recording.reader.pointer(gesture.ended) else None
        checked = await self.recorder.attach_effect(
            screens[before].path.read_bytes(),
            after.path.read_bytes(),
            confirm,
            timeout=_patient(took, _MIN_WAIT),
            hovered=self._pixel(hovered, after) if hovered else None,
            search=self.search,
        )
        pause = until - gesture.ended
        waits_itself = checked or not following or following.kind in _POINTED
        if not waits_itself and confirm and pause >= _MIN_PAUSE:
            self.recorder.record_idle(round(pause, 1), 'the screen was still changing')


_POINTED = ('click', 'double', 'drag')


def nearest_text(texts: list[dict], place: tuple[int, int]) -> str | None:
    """The text closest to the place, such as the label of a button or below an icon."""
    x, y = place
    # A label is wide and low, so being on another line counts more than being further along it
    near = [(abs(t['x'] - x) + 2 * abs(t['y'] - y), t['text'].strip()) for t in texts if t.get('confidence', 0) >= 0.8]
    distance, text = min(near, default=(0, ''))
    return text[:60] if len(text) > 1 and distance <= 110 else None


async def convert(
    recording: Recording,
    playbook: Path,
    *,
    goal: str = '',
    search: ScreenSearch | None = None,
) -> Converted:
    """Write the playbook (with ``img/`` and the sidecar) for *recording*."""
    if not recording.reader.gestures:
        raise RecordingError('nothing was clicked or typed in the recording')
    recorder = PlaybookRecorder(playbook, goal=goal, source='a recorded session')
    converter = _Converter(recording, recorder, search or ScreenSearch())
    await converter.convert()
    return Converted(recorder.finalize(), recorder.action_count, converter.notes)
