"""Which QEMU disk files no VM, instance or recipe needs any more, and deleting them."""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

_BASE = '-base.qcow2'
_NVRAM = '-nvram.fd'
_RECIPE_BASE = '-recipebase-'


@dataclass
class OrphanDisks:
    """Files that can be reclaimed, in the order they are listed."""

    disks: list[Path] = field(default_factory=list)
    recipe_bases: list[Path] = field(default_factory=list)

    @property
    def files(self) -> list[Path]:
        return [*self.disks, *self.recipe_bases]


@dataclass
class Deleted:
    files: int = 0
    bytes: int = 0


def is_run_artifact(name: str) -> bool:
    """Overlays and dev-session disks: never pruned by name, whatever the database says."""
    return '-overlay-' in name or '-dev-' in name


def find_orphan_disks(disk_dir: Path, referenced: set[str]) -> list[Path]:
    """Base disks (each followed by its varstore) and lone varstores of unregistered names.

    Args:
        disk_dir: The managed QEMU disk directory
        referenced: Names of every registered VM and instance
    """
    orphans: dict[Path, None] = {}  # ordered, without duplicates
    for suffix in (_BASE, _NVRAM):
        for path in sorted(disk_dir.glob(f'*{suffix}')):
            stem = path.name.removesuffix(suffix)
            if is_run_artifact(path.name) or stem in referenced:
                continue
            for candidate in (path, path.with_name(f'{stem}{_NVRAM}')):
                if candidate.exists():
                    orphans[candidate] = None
    return list(orphans)


def find_stale_recipe_bases(cache_dir: Path, live_hashes: set[str]) -> list[Path]:
    """Cached recipe base disks that no recipe environment resolves to; losing one costs a rebuild.

    A ``<hash>.partial-<pid>-<token>.qcow2`` is an install in progress and never listed: unlinking
    it would drop the running QEMU onto an unlinked inode and lose the install without an error.
    Leftovers of dead attempts are reclaimed by the next build of the same base, under its lock.
    """
    return [
        path
        for path in sorted(cache_dir.glob(f'*{_RECIPE_BASE}*.qcow2'))
        if '.partial' not in path.name and path.stem.rsplit(_RECIPE_BASE, 1)[-1] not in live_hashes
    ]


def physical_size(path: Path) -> int:
    """On-disk footprint of ``path`` in bytes; 0 if it is gone.

    Allocated blocks, not the logical size: a CoW-cloned base that shares blocks with its
    template reports what deleting it reclaims.
    """
    try:
        st = path.stat()
    except OSError:
        return 0
    blocks = getattr(st, 'st_blocks', None)
    return st.st_size if blocks is None else blocks * 512


def delete_files(paths: Iterable[Path]) -> Deleted:
    """Delete files; one that cannot be deleted is logged and not counted."""
    deleted = Deleted()
    for path in paths:
        size = physical_size(path)
        try:
            path.unlink()
        except OSError as e:
            log.warning(f"Failed to remove {path}: {e}")
            continue
        deleted.files += 1
        deleted.bytes += size
    return deleted
