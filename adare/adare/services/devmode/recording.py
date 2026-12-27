"""Recording mixin for DevModeService: a person works in the VM, ADARE writes the playbook."""

import asyncio
import logging
import signal
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.exc import SQLAlchemyError

from adare.core.dto.devmode import DevRecordingConvertRequest, DevRecordingResult, DevSessionRecordRequest
from adare.core.result import Result

if TYPE_CHECKING:
    from adare.backend.experiment.vlm.text_target import TextReader

log = logging.getLogger(__name__)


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

    async def _record(self, request: DevSessionRecordRequest) -> DevRecordingResult:
        from adare.backend.experiment.vlm.text_target import text_reader
        from adare.backend.recording.capture import RecordingError, SessionRecorder

        session = await self._manager.get_or_restore_session(request.session_id)
        ctx = session.experiment_ctx if session else None
        if ctx is None or not session.is_running:
            raise RecordingError(f"session '{request.session_id}' is not running")
        if ctx.hypervisor_type != 'qemu':
            raise RecordingError('only QEMU VMs can be recorded')
        recorder = SessionRecorder(ctx.vm, _new_folder(request.output_file), request.on_gesture)
        stop, loop = asyncio.Event(), asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGINT, stop.set)
        try:
            await recorder.start()
            if request.on_ready:
                request.on_ready()
            await stop.wait()
        finally:
            loop.remove_signal_handler(signal.SIGINT)
            if recorder.is_recording:
                await recorder.stop()
        server = getattr(ctx, 'mcp_server', None)
        read = text_reader(server.server_url) if server and getattr(server, 'server_url', None) else None
        return await _convert(recorder.folder, request.output_file, request.goal, read)


async def _convert(
    folder: Path, playbook: Path, goal: str, read_texts: 'TextReader | None' = None
) -> DevRecordingResult:
    from adare.backend.recording.capture import Recording
    from adare.backend.recording.convert import convert

    done = await convert(Recording.load(folder), playbook, goal=goal, read_texts=read_texts)
    return DevRecordingResult(done.playbook, folder, done.steps, done.notes)


def _new_folder(playbook: Path) -> Path:
    """A folder beside the playbook that does not exist yet: recordings are never overwritten."""
    base = playbook.with_name(f'{playbook.stem}_recording')
    folder, number = base, 2
    while folder.exists():
        folder, number = base.with_name(f'{base.name}_{number}'), number + 1
    return folder
