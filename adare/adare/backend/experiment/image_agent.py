"""Remember whether a VM image already holds the current guest agent.

A run installs the agent when the image has none or another version (see
``agent_installer``). The run boots a throw-away overlay, so the image never learns:
every run of it installs again, which takes minutes and fails now and then when many
runs do it at once. Whether an image is current is only known once a guest was asked.
Each run records the answer per image hash, together with the wheel versions it was
compared with; a batch reads it before it starts.
"""

import json
import logging
import os
from collections.abc import Iterable
from pathlib import Path

log = logging.getLogger(__name__)

_FILENAME = 'image_agents.json'


def _path() -> Path:
    from adare.config.configdirectory import STATE_DIR

    return Path(STATE_DIR) / _FILENAME


def _load() -> dict[str, dict]:
    try:
        data = json.loads(_path().read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning(f"Ignoring unreadable {_path()}: {e}")
        return {}
    return data if isinstance(data, dict) else {}


def record(vm_hash: str | None, expected: dict[str, str], current: bool) -> None:
    """Note whether the image ``vm_hash`` holds the agent versions ``expected``. Never raises on I/O errors."""
    if not vm_hash or not expected:
        return
    data = _load()
    entry = {'versions': expected, 'current': current}
    if data.get(vm_hash) == entry:
        return
    data[vm_hash] = entry
    target = _path()
    tmp = target.with_name(f'{target.name}.{os.getpid()}.tmp')
    try:
        # Two runs may write at once: the later one wins and a lost entry is noted by the next run
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n')
        os.replace(tmp, target)
    except OSError as e:
        log.warning(f"Could not note the agent version of the image: {e}")


def is_outdated(vm_hash: str | None, expected: dict[str, str]) -> bool | None:
    """True if runs of this image reinstall the agent, False if not, None if no run has told yet."""
    entry = _load().get(vm_hash or '')
    if not entry or not expected:
        return None
    same_versions = entry.get('versions') == expected
    if entry.get('current'):
        return not same_versions  # it holds the recorded versions, so any others are a mismatch
    return True if same_versions else None


def outdated_environments(environments: Iterable[str], expected: dict[str, str]) -> list[str]:
    """Those of ``environments`` whose image is known to hold an outdated agent, or none."""
    from adare.database.api.environment import EnvironmentDbApi

    outdated = []
    with EnvironmentDbApi() as api:
        for name in environments:
            environment = api.get_current_environment(name)
            vm = environment.vm if environment else None
            vm_hash = (environment.vm_hash or (vm.hash if vm else None)) if environment else None
            if is_outdated(vm_hash, expected):
                outdated.append(name)
    return outdated


def record_for_environment(environment_ulid: str | None, expected: dict[str, str], current: bool) -> None:
    """:func:`record` for the image of an environment version. Only a note: it never fails a run."""
    from sqlalchemy.exc import SQLAlchemyError

    from adare.database.api.environment import EnvironmentDbApi

    if not environment_ulid:
        return
    try:
        with EnvironmentDbApi() as api:
            environment = api.get_environment_by_ulid(environment_ulid)
            if environment is None:
                return
            vm_hash = environment.vm_hash or (environment.vm.hash if environment.vm else None)
    except SQLAlchemyError as e:
        log.warning(f"Could not note the agent version of the image: {e}")
        return
    record(vm_hash, expected, current)
