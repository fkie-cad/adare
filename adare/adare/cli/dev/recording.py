"""CLI handler for ``adare dev record``: work in the VM yourself, ADARE writes the playbook."""

from pathlib import Path

from adare.api import AdareAPI
from adare.cli.dev._helpers import _resolve_session_id
from adare.cli.dev.agent import (
    _create_verify_baseline,
    _delete_verify_baseline,
    _parse_validate,
    _resolve_project_directory,
    print_criteria,
    verify_by_replays,
)
from adare.cli.utils import handle_api_error
from adare.console import print_success_message
from adare.core.dto.devmode import DevRecordingConvertRequest, DevSessionRecordRequest


def exec_dev_record(arguments):
    """Record a session (or convert an earlier recording), then check how reproducible the playbook is."""
    api = AdareAPI()
    playbook = Path(arguments.output).resolve()
    if arguments.recording:
        folder = Path(arguments.recording).resolve()
        result = api.devmode.convert_recording(DevRecordingConvertRequest(folder, playbook, arguments.goal or ''))
        if not result.success:
            handle_api_error(result)  # exits
        _report(result.data, None)
        return

    project_directory = _resolve_project_directory(arguments, arguments.session_id)
    session_id = _resolve_session_id(arguments.session_id, project_directory)
    baseline = arguments.verify and _create_verify_baseline(api, session_id)
    try:
        result = api.devmode.record_session(
            DevSessionRecordRequest(
                session_id=session_id,
                output_file=playbook,
                goal=arguments.goal or '',
                on_gesture=lambda gesture: print(f'  • {_describe(gesture)}'),
                on_ready=lambda: print('● Recording. Work in the VM window, then press Ctrl+C here to finish.'),
            )
        )
        if not result.success:
            handle_api_error(result)  # exits
        replays = None
        if _parse_validate(result.data.playbook) and baseline:
            replays, _ = verify_by_replays(
                api, session_id, result.data.playbook, arguments.replays, result.data.recording
            )
        _report(result.data, replays)
        if replays and replays[0] < replays[1]:
            exit(1)
    finally:
        if baseline:
            _delete_verify_baseline(api, session_id)


def _describe(gesture) -> str:
    """One line for a step while it is recorded. Typed text may be a password, so only its length is shown."""
    if gesture.kind == 'type':
        return f'typed {len(gesture.text)} characters'
    if gesture.kind == 'key':
        return f'pressed {gesture.text}'
    if gesture.kind == 'scroll':
        return f'scrolled {gesture.text} by {gesture.amount}'
    return {'click': 'clicked', 'double': 'double-clicked', 'drag': 'dragged'}[gesture.kind]


def _report(done, replays) -> None:
    print_criteria(done.playbook, replays)
    for note in done.notes:
        print(f'  ⚠ {note}')
    print_success_message(
        title=f'Recorded {done.steps} steps',
        next_steps=[f'Playbook: {done.playbook}', f'Raw recording (holds everything you typed): {done.recording}'],
        tip=f'Convert it again with: adare dev record --from {done.recording} -o {done.playbook}',
    )
