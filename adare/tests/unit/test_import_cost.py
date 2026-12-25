"""Heavy optional dependencies must stay off the import path of common commands.

Every CLI invocation pays for what its modules import at load time. These run in
a fresh interpreter because the test process itself has long since imported
everything.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def _loaded_after_import(module: str, candidates: list[str]) -> list[str]:
    code = f'import sys, {module}; print(" ".join(m for m in {candidates!r} if m in sys.modules))'
    out = subprocess.run([sys.executable, '-c', code], check=True, capture_output=True, text=True).stdout
    return out.split()


@pytest.mark.parametrize('module', ['adare.database.init', 'adare.services.vm_service'])
def test_db_commands_do_not_import_pandas_or_http_stacks(module):
    assert _loaded_after_import(module, ['pandas', 'requests', 'aiohttp']) == []


def test_data_retrieval_api_still_importable_from_package():
    from adare.database.api import DataRetrievalApi
    from adare.database.api.frontend import DataRetrievalApi as Direct

    assert DataRetrievalApi is Direct


def _loaded_after_command(args: list[str], candidates: list[str], home: Path) -> list[str]:
    """Run a CLI command in a fresh interpreter; which of ``candidates`` it imported."""
    code = (
        'import sys\n'
        'from adare.run import cli\n'
        f'cli({args!r}, standalone_mode=False)\n'
        f'print(" ".join(m for m in {candidates!r} if m in sys.modules), file=sys.stderr)\n'
    )
    done = subprocess.run(
        [sys.executable, '-c', code],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, 'ADARE_HOME': str(home)},
    )
    json.loads(done.stdout)
    return done.stderr.splitlines()[-1].split()


@pytest.mark.parametrize(
    'command',
    [
        ['runs', 'list'],
        ['env', 'list'],
        ['experiment', 'list'],
        ['project', 'list'],
        ['vm', 'list'],
        ['vm', 'usage'],
        ['testfunction', 'list'],
        ['dev', 'list'],
    ],
    ids=' '.join,
)
def test_structured_list_commands_do_not_import_pandas(command, tmp_path):
    """Only the Rich tables are built from DataFrames; pandas alone costs more than the whole command."""
    assert _loaded_after_command([*command, '--json'], ['pandas', 'numpy', 'cv2'], tmp_path) == []


@pytest.mark.parametrize('module', ['adare.cli.dev', 'adare.api', 'adare.helperfunctions.image'])
def test_dev_commands_load_image_libraries_only_to_compare_images(module):
    assert _loaded_after_import(module, ['cv2', 'numpy']) == []


def test_the_api_types_do_not_import_the_dev_backend():
    assert (
        _loaded_after_import('adare.core.dto.devmode', ['adare.backend.devmode', 'adare.backend.experiment', 'fastmcp'])
        == []
    )
