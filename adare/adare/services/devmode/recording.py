"""Recording mixin for DevModeService: a person works in the VM, ADARE writes the playbook."""

import asyncio
import logging
import signal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import SQLAlchemyError

from adare.backend.recording import files
from adare.core.dto.devmode import (
    DevCompareFilesRequest,
    DevRecordingConvertRequest,
    DevRecordingResult,
    DevSessionRecordRequest,
)
from adare.core.result import Result

if TYPE_CHECKING:
    from adare.backend.experiment.vlm.effect_choice import ScreenSearch

log = logging.getLogger(__name__)

#: How often the files are listed after a replay until they are as in the recording, and the pause between (seconds)
_LOOKS, _LOOK_AGAIN = 3, 2.0


class RecordingMixin:
    """Record a session, or convert an earlier recording again."""

    def record_session(self, request: DevSessionRecordRequest) -> Result[DevRecordingResult]:
        """Record until Ctrl-C, then write the playbook."""
        from adare.backend.experiment.vlm.exceptions import PlaybookRecordingError
        from adare.backend.recording.capture import RecordingError

        try:
            return Result.ok(asyncio.run(self._record(request)))
        except (RecordingError, PlaybookRecordingError) as exc:
            return Result.fail('RECORDING_FAILED', str(exc))
        except (RuntimeError, SQLAlchemyError, OSError) as exc:
            log.error('Recording failed: %s', exc, exc_info=True)
            return Result.fail('INTERNAL_ERROR', str(exc))

    def convert_recording(self, request: DevRecordingConvertRequest) -> Result[DevRecordingResult]:
        """Write the playbook for a recording folder."""
        from adare.backend.experiment.vlm.exceptions import PlaybookRecordingError
        from adare.backend.recording.capture import RecordingError

        try:
            return Result.ok(asyncio.run(_convert(request.recording, request.output_file, request.goal)))
        except (RecordingError, PlaybookRecordingError, OSError) as exc:
            return Result.fail('RECORDING_FAILED', str(exc))

    def compare_files(self, request: DevCompareFilesRequest) -> Result[list[str]]:
        """What the VM did to other files than the person in the recording did; empty if it is the same."""
        try:
            return Result.ok(asyncio.run(self._compare_files(request)))
        except (files.FileListError, SQLAlchemyError, OSError, RuntimeError) as exc:
            return Result.fail('FILES_NOT_COMPARED', str(exc))

    async def _compare_files(self, request: DevCompareFilesRequest) -> list[str]:
        kept = files.load(request.recording)
        if kept is None:
            raise files.FileListError('the recording has no list of files')
        session = await self._manager.get_or_restore_session(request.session_id)
        ctx = session.experiment_ctx if session else None
        if ctx is None or getattr(ctx, 'client', None) is None:
            raise files.FileListError(f"session '{request.session_id}' has no agent")
        before, person = kept
        found: list[str] = []
        for attempt in range(_LOOKS):  # a program may still be writing
            if attempt:
                await asyncio.sleep(_LOOK_AGAIN)
            after = await files.list_files(ctx.client, ctx.vm.guest_os)
            found = files.differences(person, files.compare(before, after))
            if not found:
                break
        return found

    async def _record(self, request: DevSessionRecordRequest) -> DevRecordingResult:
        from adare.backend.experiment.vlm.effect_choice import screen_search
        from adare.backend.recording.capture import RecordingError, SessionRecorder

        session = await self._manager.get_or_restore_session(request.session_id)
        ctx = session.experiment_ctx if session else None
        if ctx is None or not session.is_running:
            raise RecordingError(f"session '{request.session_id}' is not running")
        if ctx.hypervisor_type != 'qemu':
            raise RecordingError('only QEMU VMs can be recorded')
        recorder = SessionRecorder(ctx.vm, _new_folder(request.output_file), request.on_gesture)
        before = await _files(ctx)
        stop, loop = asyncio.Event(), asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGINT, stop.set)
        try:
            await recorder.start()
            if request.on_ready:
                request.on_ready()
            await stop.wait()
        finally:
            loop.remove_signal_handler(signal.SIGINT)
            recording = await recorder.stop() if recorder.is_recording else None
        if before is not None and (after := await _files(ctx)) is not None:
            changes = files.compare(before, after)
            texts = [g.text for g in recording.reader.gestures if g.kind == 'type'] if recording else []
            changes.typed = await files.find_typed(ctx.client, before, after, changes, texts)
            files.save(recorder.folder, before, changes)
        server = getattr(ctx, 'mcp_server', None)
        search = screen_search(server.server_url) if server and getattr(server, 'server_url', None) else None
        return await _convert(recorder.folder, request.output_file, request.goal, search)


async def _files(ctx: Any) -> 'files.Listing | None':
    """The files of the user in the guest, or ``None`` if there is no agent to ask."""
    client = getattr(ctx, 'client', None)
    if client is None:
        return None
    try:
        return await files.list_files(client, ctx.vm.guest_os)
    except files.FileListError as exc:
        log.warning('The files of the guest could not be listed: %s', exc)
        return None


async def _convert(folder: Path, playbook: Path, goal: str, search: 'ScreenSearch | None' = None) -> DevRecordingResult:
    from adare.backend.recording.capture import Recording
    from adare.backend.recording.convert import convert

    done = await convert(Recording.load(folder), playbook, goal=goal, search=search)
    return DevRecordingResult(done.playbook, folder, done.steps, done.notes)


def _new_folder(playbook: Path) -> Path:
    """A folder beside the playbook that does not exist yet: recordings are never overwritten."""
    base = playbook.with_name(f'{playbook.stem}_recording')
    folder, number = base, 2
    while folder.exists():
        folder, number = base.with_name(f'{base.name}_{number}'), number + 1
    return folder
