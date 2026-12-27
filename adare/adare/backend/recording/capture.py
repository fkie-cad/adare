"""Log what a person does in a QEMU guest: every input, and every screen that differs from the one before.

QEMU traces the inputs with exact times into a file of their own. A screenshot takes it a few
milliseconds, so the screen is watched all the time: the picture from *before* a click exists already
when the click arrives. Nothing is installed or run in the guest.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .inputs import Gesture, GestureReader, InputEvent, read_event

if TYPE_CHECKING:
    from adare.hypervisor.qemu.vm import QEMUVM

log = logging.getLogger(__name__)

_INTERVAL = 0.2  # seconds between two looks at the screen
_MIN_CHANGED = 60  # pixels: a blinking cursor is not a new screen
#: Screens kept between two inputs: the first and the last ones, so that a video does not fill the disk
_KEPT_BETWEEN_INPUTS = 12

INPUTS, SCREENS, INFO = 'inputs.log', 'screens', 'recording.json'


class RecordingError(RuntimeError):
    """A recording cannot be made or read."""


@dataclass(frozen=True)
class Screen:
    """The screen from ``finished`` on, until the next one. QEMU took the picture after ``started``."""

    started: float
    finished: float
    path: Path


@dataclass
class Recording:
    """What a recording folder holds."""

    folder: Path
    reader: GestureReader
    screens: list[Screen]
    ended: float

    @classmethod
    def load(cls, folder: Path) -> Recording:
        """Read a folder; also one whose recording was cut off."""
        reader = GestureReader()
        try:
            lines = (folder / INPUTS).read_text(errors='replace').splitlines()
        except OSError as exc:
            raise RecordingError(f'{folder} is not a recording: {exc}') from exc
        reader.feed(event for line in lines if (event := read_event(line)))
        screens = []
        for path in sorted((folder / SCREENS).glob('*.png')):
            started, finished = path.stem.split('_')
            screens.append(Screen(float(started), float(finished), path))
        if not screens:
            raise RecordingError(f'{folder} holds no screens')
        info = folder / INFO
        ended = json.loads(info.read_text())['ended'] if info.exists() else screens[-1].finished
        return cls(folder, reader, screens, ended)


@dataclass
class SessionRecorder:
    """Records a running VM into *folder* until :meth:`stop`."""

    vm: QEMUVM
    folder: Path
    on_gesture: Callable[[Gesture], None] | None = None
    is_recording: bool = False
    _reader: GestureReader = field(default_factory=GestureReader)
    _shown: int = 0
    _position: int = 0  # read so far in the log
    _last: object = None  # the last kept screen, decoded
    _quiet: list[Path] = field(default_factory=list)  # screens since the last input
    _task: asyncio.Task | None = None

    async def start(self) -> None:
        """Begin. Raises RecordingError if the VM shows no screen or QEMU cannot log its inputs."""
        (self.folder / SCREENS).mkdir(parents=True)
        await self._look()
        # QEMU writes the file itself, next to the screenshots that it also writes
        await self._monitor(f'logfile "{self.folder / INPUTS}"')
        if not await self.vm.enable_input_tracing():
            await self._stop_tracing()
            raise RecordingError('QEMU cannot trace input events (it needs the trace backend "log")')
        self.is_recording = True
        self._task = asyncio.create_task(self._watch())

    async def stop(self) -> Recording:
        """End the recording and return it."""
        self.is_recording = False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        try:
            await self._look()
        except RecordingError as exc:
            log.warning('No last screen: %s', exc)
        await self._stop_tracing()
        (self.folder / '.screen.ppm').unlink(missing_ok=True)
        (self.folder / INFO).write_text(json.dumps({'ended': time.time(), 'vm': self.vm.vm_name}))
        return Recording.load(self.folder)

    async def _monitor(self, command: str) -> None:
        response = await self.vm._send_qmp_command(
            {'execute': 'human-monitor-command', 'arguments': {'command-line': command}}
        )
        if response.get('return'):  # the monitor answers only with errors here
            raise RecordingError(f'QEMU cannot log the inputs: {response["return"].strip()}')
        if 'return' not in response:
            raise RecordingError(f'QEMU cannot log the inputs: {response.get("error")}')

    async def _stop_tracing(self) -> None:
        await self.vm.disable_input_tracing()
        try:
            await self._monitor('logfile /dev/stderr')
        except RecordingError as exc:
            log.debug('QEMU keeps logging to the recording: %s', exc)

    async def _watch(self) -> None:
        while True:
            began = time.monotonic()
            try:
                await self._look()
            except RecordingError as exc:
                log.warning('Screen missed: %s', exc)
            self._read_inputs()
            await asyncio.sleep(max(0.02, _INTERVAL - (time.monotonic() - began)))

    async def _look(self) -> None:
        """Keep the screen if it changed."""
        picture = self.folder / '.screen.ppm'
        started = time.time()
        ok, error = await self.vm.send_qmp_screenshot(str(picture))
        finished = time.time()
        if not ok:
            raise RecordingError(f'no screenshot: {error}')
        path = self.folder / SCREENS / f'{started:.4f}_{finished:.4f}.png'
        if await asyncio.to_thread(self._keep_if_changed, picture, path):
            self._quiet.append(path)
            if len(self._quiet) > _KEPT_BETWEEN_INPUTS:
                self._quiet.pop(1).unlink(missing_ok=True)

    def _keep_if_changed(self, picture: Path, path: Path) -> bool:
        import cv2

        from adare.helperfunctions.image import count_changed_pixels

        image = cv2.imread(str(picture), cv2.IMREAD_COLOR)
        if image is None:
            raise RecordingError(f'unreadable screenshot {picture}')
        if self._last is not None and count_changed_pixels(self._last, image) < _MIN_CHANGED:
            return False
        self._last = image
        return bool(cv2.imwrite(str(path), image, [cv2.IMWRITE_PNG_COMPRESSION, 2]))

    def _read_inputs(self) -> None:
        try:
            with (self.folder / INPUTS).open('rb') as file:
                file.seek(self._position)
                lines = file.read().splitlines(keepends=True)
        except OSError as exc:
            log.debug('No inputs yet: %s', exc)
            return
        complete = [line for line in lines if line.endswith(b'\n')]
        self._position += sum(map(len, complete))
        now = time.time()
        events = [event for line in complete if (event := read_event(line.decode(errors='replace'), now))]
        if any(_acts(event) for event in events):
            self._quiet.clear()
        self._reader.feed(events)
        done = len(self._reader.gestures) - 1  # the last one may still grow
        for gesture in self._reader.gestures[self._shown : done] if self.on_gesture else ():
            self.on_gesture(gesture)
        self._shown = max(self._shown, done)


def _acts(event: InputEvent) -> bool:
    return event.kind in ('button', 'key')
