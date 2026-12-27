"""What a session did to the files of the user, and whether a replay did the same.

The screen does not show everything: with two rows that look alike, a replay deletes the other file and each
check of the screen holds. Only files a person works with count. Programs write to hidden folders and
``AppData`` all the time.
"""

from __future__ import annotations

import glob
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

FILES = 'files.json'

#: Size and time of the last change by path
Listing = dict[str, tuple[int, float]]

_ROOTS = {'windows': 'C:\\Users'}
_ROOT = '/home'
_LIST_TIMEOUT = 180.0  # seconds
#: Folders of programs, and what they write beside a document while it is open
_NOT_THE_USERS = re.compile(
    r'[\\/](\.|AppData[\\/]|snap[\\/]|ntuser|~\$|desktop\.ini$|Thumbs\.db$|[^\\/]*(~|\.tmp|\.part|\.crdownload)$)',
    re.IGNORECASE,
)
#: Numbers of a name that has a date or a time in it, such as a screenshot
_DATED = re.compile(r'\d{4}[-_.]?\d\d[-_.]?\d\d|\d\d[-_.:]\d\d[-_.:]\d\d')
#: More files than this are the work of a program, for example an unpacked archive
_MAX_TESTS = 5


class GuestFiles(Protocol):
    """The part of the connection to the guest that is needed here."""

    async def get_filesystem_snapshot(self, root_path: str = ..., timeout: float = ...) -> dict[str, Any]: ...


@dataclass
class FileChanges:
    created: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)

    def kinds(self) -> dict[str, list[str]]:
        return {'created': self.created, 'deleted': self.deleted, 'changed': self.changed}

    def __bool__(self) -> bool:
        return any(self.kinds().values())


class FileListError(RuntimeError):
    """The files of the guest could not be listed."""


async def list_files(guest: GuestFiles, guest_os: str) -> Listing:
    """The files of all users in the guest."""
    root = _ROOTS.get(guest_os.lower(), _ROOT)
    try:
        answer = await guest.get_filesystem_snapshot(root_path=root, timeout=_LIST_TIMEOUT)
    except (RuntimeError, OSError) as exc:
        raise FileListError(str(exc)) from exc
    if answer.get('status') != 'success':
        raise FileListError(str(answer.get('message', 'unknown error')))
    return {
        path: (int(info['size']), float(info['mtime']))
        for path, info in answer.get('snapshot', {}).items()
        if not _NOT_THE_USERS.search(path)
    }


def compare(before: Listing, after: Listing) -> FileChanges:
    return FileChanges(
        created=sorted(after.keys() - before.keys()),
        deleted=sorted(before.keys() - after.keys()),
        changed=sorted(path for path in before.keys() & after.keys() if before[path] != after[path]),
    )


def differences(person: FileChanges, replay: FileChanges) -> list[str]:
    """What the replay did to other files than the person. Dates in names may differ."""
    found = []
    for kind, paths in person.kinds().items():
        wanted, got = ({_undated(path): path for path in side} for side in (paths, replay.kinds()[kind]))
        found += [f'not {kind}: {wanted[name]}' for name in sorted(wanted.keys() - got.keys())]
        found += [f'{kind} in the replay only: {got[name]}' for name in sorted(got.keys() - wanted.keys())]
    return found


def _undated(path: str) -> str:
    return re.sub(r'\d+', '#', path) if _DATED.search(path) else path


def file_tests(changes: FileChanges) -> list[dict[str, Any]]:
    """Tests that the files are there or gone, as arguments of ``PlaybookRecorder.add_test``.

    Not for many files, and not for names with a date in them.
    """
    if len(changes.created) + len(changes.deleted) > _MAX_TESTS:
        return []
    wanted = [(path, 'file_exists', 'is there') for path in changes.created]
    wanted += [(path, 'file_does_not_exist', 'is gone') for path in changes.deleted]
    tests: list[dict[str, Any]] = []
    for path, function, state in wanted:
        if _DATED.search(path) or '{{' in path or '!/' in path:
            continue
        name = re.split(r'[\\/]', path)[-1]
        slug = re.sub(r'[^a-z0-9]+', '_', f'{name} {state}'.lower()).strip('_')
        tests.append(
            {
                'name': f'{len(tests) + 1}_{slug}',
                'function': f'standard.{function}',
                'parameter': {'dst': glob.escape(path)},
                'description': f'{name} {state}',
            }
        )
    return tests


def save(folder: Path, before: Listing, changes: FileChanges) -> None:
    """Keep what a replay is compared with beside the recording."""
    (folder / FILES).write_text(json.dumps({**changes.kinds(), 'before': before}))


def load(folder: Path) -> tuple[Listing, FileChanges] | None:
    """What :func:`save` kept; ``None`` for a recording without it."""
    if not (folder / FILES).is_file():
        return None
    kept = json.loads((folder / FILES).read_text())
    before = {path: (int(size), float(time)) for path, (size, time) in kept.pop('before').items()}
    return before, FileChanges(**kept)
