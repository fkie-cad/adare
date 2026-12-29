"""Where a pull saves its files on the host."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from adare.backend.experiment.execution.simple_actions import SimpleActionsExecutor
from adare.types.playbook import PullAction

pytestmark = pytest.mark.unit


@pytest.fixture
def pull(tmp_path):
    client = AsyncMock()
    client.pull_file_chunked.return_value = {'file_size': 1, 'chunks_transferred': 1}
    executor = SimpleActionsExecutor(client, MagicMock(), vm=MagicMock(), experiment_run_directory=tmp_path)

    async def run(src, dst=None):
        """The saved paths, relative to the artifacts folder."""
        client.pull_file_chunked.reset_mock()
        assert (await executor.execute_pull(PullAction(src=src, dst=dst, mode='websocket'))).success
        calls = client.pull_file_chunked.call_args_list
        return [call.kwargs['host_path'].relative_to(tmp_path / 'artifacts').as_posix() for call in calls]

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('src', 'dst', 'saved'),
    [
        ('/var/log/app.log', None, ['var/log/app.log']),
        (r'C:\logs\app.log', None, ['logs/app.log']),
        ('/var/log/app.log', 'my.log', ['my.log']),
        ('/var/log/app.log', 'out/', ['out/app.log']),
        (r'C:\logs\app.log', 'out/', ['out/app.log']),
        ('/home/user/evidence/', 'out/', ['out/evidence']),
        (['/tmp/a.txt', '/tmp/b.txt'], 'out', ['out/a.txt', 'out/b.txt']),
        ([r'C:\a.txt', 'C:/x/b.txt'], 'out', ['out/a.txt', 'out/b.txt']),
    ],
)
async def test_where_a_pull_saves(pull, src, dst, saved):
    assert await pull(src, dst) == saved


@pytest.mark.asyncio
async def test_only_another_file_under_the_same_name_is_a_warning(pull, caplog):
    with caplog.at_level(logging.WARNING):
        await pull('/a/log.txt', 'log.txt')
        await pull('/a/log.txt', 'log.txt')
        assert 'replaces' not in caplog.text
        await pull('/b/log.txt', 'log.txt')
    assert 'Pull of /b/log.txt replaces the artifact of /a/log.txt' in caplog.text
