"""The rules behind ``adare vm prune``, on empty files."""

from pathlib import Path

import pytest

from adare.services.vm_prune import delete_files, find_orphan_disks, find_stale_recipe_bases, physical_size

pytestmark = pytest.mark.unit


def _names(paths: list[Path]) -> list[str]:
    return [path.name for path in paths]


@pytest.mark.parametrize(
    ('files', 'referenced', 'orphans'),
    [
        (['a-base.qcow2', 'a-nvram.fd'], set(), ['a-base.qcow2', 'a-nvram.fd']),
        (['a-base.qcow2', 'a-nvram.fd'], {'a'}, []),
        (['a-nvram.fd'], set(), ['a-nvram.fd']),
        (['b-nvram.fd', 'c-base.qcow2'], set(), ['c-base.qcow2', 'b-nvram.fd']),
        (['a-overlay-1-base.qcow2', 'a-dev-1-nvram.fd'], set(), []),
        (['a.qcow2', 'a.json', 'a-overlay-1.qcow2'], set(), []),
    ],
    ids=['base-and-varstore', 'registered', 'lone-varstore', 'order', 'run-artifacts', 'other-files'],
)
def test_orphan_disks(tmp_path, files, referenced, orphans):
    for name in files:
        (tmp_path / name).touch()

    assert _names(find_orphan_disks(tmp_path, referenced)) == orphans


def test_stale_recipe_bases(tmp_path):
    for name in ('w-recipebase-live.qcow2', 'w-recipebase-old.qcow2', 'w-recipebase-old.partial-1-a.qcow2', 'w.qcow2'):
        (tmp_path / name).touch()

    assert _names(find_stale_recipe_bases(tmp_path, {'live'})) == ['w-recipebase-old.qcow2']


def test_a_missing_directory_has_no_orphans(tmp_path):
    assert find_orphan_disks(tmp_path / 'none', set()) == []
    assert find_stale_recipe_bases(tmp_path / 'none', set()) == []


def test_delete_files_counts_only_what_it_deleted(tmp_path):
    present = tmp_path / 'a'
    present.write_bytes(b'x' * 4096)
    size = physical_size(present)

    deleted = delete_files([present, tmp_path / 'gone'])

    assert (deleted.files, deleted.bytes) == (1, size)
    assert not present.exists()
