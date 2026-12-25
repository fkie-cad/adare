"""`adare mcp ...` starts a CV server whose output must never block it."""

import subprocess
import sys

import pytest

from adare.cli import mcp

pytestmark = pytest.mark.unit

# Far more than a pipe holds (64 KB), then the marker that says it got past its own output
CHATTY = "import pathlib, sys, time; print('x' * 300_000); print('last words'); sys.stdout.flush(); {end}"


@pytest.fixture
def start(monkeypatch, tmp_path):
    """Start the manager with a stand-in for the server; it counts as running once it wrote ``up``."""
    real_popen = subprocess.Popen
    marker = tmp_path / 'up'

    async def no_wait(_seconds):
        import time

        time.sleep(0.1)

    async def is_running(_self):
        return marker.exists()

    async def run(end, **options):
        script = CHATTY.format(end=end.format(marker=marker))
        monkeypatch.setattr(
            mcp.subprocess, 'Popen', lambda cmd, **kwargs: real_popen([sys.executable, '-c', script], **kwargs)
        )
        monkeypatch.setattr(mcp.asyncio, 'sleep', no_wait)
        monkeypatch.setattr(mcp.MCPServerManager, '_is_server_running', is_running)
        manager = mcp.MCPServerManager(**options)
        try:
            return await manager.start_server()
        finally:
            manager.stop_server()

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize('with_log', [False, True])
async def test_a_chatty_server_gets_up(start, tmp_path, with_log):
    log_file = tmp_path / 'server.log' if with_log else None
    assert await start("pathlib.Path(r'{marker}').touch(); time.sleep(30)", log_file=log_file)
    if log_file:
        assert 'last words' in log_file.read_text()


@pytest.mark.asyncio
async def test_a_server_that_does_not_start_shows_its_last_output(start, capsys):
    assert not await start('time.sleep(30)')
    assert 'last words' in capsys.readouterr().out
