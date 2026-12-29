"""Tool calls over a real socket: a slow tool never blocks the agent, a disconnect leaves nothing behind."""

import asyncio
import base64
import io
import itertools
import json
import logging
import tempfile
import threading
import time
import zipfile

import pytest
import websockets

from adarevm.core.server import AdareVMServer
from adarevm.core.tools import file_tools, system_tools
from adarevm.platforms import linux, linux_fs_snapshot

from .conftest import TOKEN

AUTH = {'Authorization': f'Bearer {TOKEN}'}

TESTFUNCTION = '''
import time
from adarelib.testset.api import TestResult, testfunction

{module_code}

@testfunction(name='{name}', description='returns a word, optionally after a nap')
def {name}(ctx, seconds: float = 0.0):
    time.sleep(seconds)
    return TestResult.success(['{word}'])
'''


def _archive(name: str = 'nap', word: str = 'one', module_code: str = '', collection: str = 'demo') -> str:
    code = TESTFUNCTION.format(name=name, word=word, module_code=module_code)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr(f'{collection}/{collection}.py', code)
    return base64.b64encode(buffer.getvalue()).decode()


class Client:
    """Sends tool calls and keeps results by call id, so calls can overlap."""

    def __init__(self, ws):
        self.ws = ws
        self.results: dict[str, dict] = {}
        self.ids = itertools.count()

    async def send(self, call_id: str, tool: str, **params):
        await self.ws.send(json.dumps({'type': 'tool_call', 'id': call_id, 'tool': tool, 'params': params}))

    async def result(self, call_id: str) -> dict:
        while call_id not in self.results:
            message = json.loads(await asyncio.wait_for(self.ws.recv(), 10))
            if message['type'] == 'tool_result':
                self.results[message['id']] = message
        return self.results[call_id]

    async def call(self, tool: str, **params) -> dict:
        call_id = f'{tool}-{next(self.ids)}'  # no clock: on Windows it can give two calls the same id
        await self.send(call_id, tool, **params)
        message = await self.result(call_id)
        assert message['success'], message
        return message['result']

    async def run_test(self, function: str, **parameter) -> dict:
        data = {'name': 't', 'function': function, 'parameter': parameter}
        return (await self.call('run_test', test_name='t', resolved_test_data=data))['result']


@pytest.fixture
def connect(agent, monkeypatch, tmp_path_factory):
    # uploads are unpacked below the temp directory: keep them out of the real one
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path_factory.mktemp('uploads')))

    def _connect():
        return websockets.connect(agent[1], additional_headers=AUTH)

    return _connect


async def _wait_until(condition, seconds: float = 5.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, 'condition not reached'
        await asyncio.sleep(0.01)


# --- nothing blocks the event loop --------------------------------------------------------


@pytest.mark.asyncio
async def test_the_agent_answers_while_a_test_runs(agent, connect):
    async with connect() as ws:
        client = Client(ws)
        await client.call('upload_testfunctions', testfunctions_data=_archive())
        assert (await client.run_test('demo.nap'))['status'] == 'SUCCESS'

        slow = {'name': 't', 'function': 'demo.nap', 'parameter': {'seconds': 1.0}}
        await client.send('slow', 'run_test', test_name='t', resolved_test_data=slow)
        await client.call('get_status')
        assert 'slow' not in client.results, 'get_status was answered only after the test'
        assert (await client.result('slow'))['result']['result']['status'] == 'SUCCESS'


@pytest.mark.asyncio
@pytest.mark.parametrize('system', ['Linux', 'Windows'])
async def test_filesystem_snapshot_runs_in_a_worker_thread(monkeypatch, system):
    from adarevm.platforms import mft_reader

    threads = []

    def snapshot(*args, **kwargs):
        threads.append(threading.current_thread())
        return {}

    monkeypatch.setattr(file_tools.platform, 'system', lambda: system)
    monkeypatch.setattr(linux_fs_snapshot.LinuxFSSnapshot, 'get_snapshot', snapshot)
    monkeypatch.setattr(linux_fs_snapshot.LinuxFSSnapshot, 'collect', lambda *a, **k: (snapshot(), 0), raising=False)
    monkeypatch.setattr(mft_reader.MFTReader, 'get_mft_snapshot', snapshot)
    result = await _silent_server()._get_filesystem_snapshot(None)

    assert result['status'] == 'success'
    assert threads and threads[0] is not threading.main_thread()


@pytest.mark.asyncio
async def test_linux_system_info_is_collected_in_a_worker_thread(monkeypatch):
    threads = []

    def record(value):
        def probe(*args):
            threads.append(threading.current_thread())
            return value

        return probe

    monkeypatch.setattr(system_tools.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(linux, 'get_os_info', record({'name': 'Demo'}))
    monkeypatch.setattr(linux, 'detect_package_manager', record('dpkg'))
    monkeypatch.setattr(linux, 'get_installed_packages', record([{'name': 'bash', 'version': '5'}]))
    result = await _silent_server()._collect_system_info(None)

    assert result['system_info'] == {
        'guest_platform': 'linux',
        'os_info': {'name': 'Demo'},
        'package_manager': 'dpkg',
        'installed_packages': [{'name': 'bash', 'version': '5'}],
    }
    assert len(threads) == 3 and threading.main_thread() not in threads


@pytest.mark.asyncio
async def test_window_screenshot_runs_in_a_worker_thread(monkeypatch):
    from adarevm.automation import gui

    threads = []
    monkeypatch.setattr(gui, 'take_window_screenshots', lambda window: threads.append(threading.current_thread()) or [])
    assert await _silent_server()._screenshot_window(None, 'Files') == []
    assert threads[0] is not threading.main_thread()


@pytest.mark.asyncio
async def test_file_chunks_are_read_in_a_worker_thread(monkeypatch, tmp_path):
    threads = []
    real_encode = base64.b64encode

    def encode(data):
        threads.append(threading.current_thread())
        return real_encode(data)

    monkeypatch.setattr(file_tools.base64, 'b64encode', encode)
    (tmp_path / 'f').write_bytes(b'abcdef')
    result = await _silent_server()._pull_file_chunk(None, str(tmp_path / 'f'), 1, chunk_size=4)

    assert (base64.b64decode(result['chunk_data']), result['total_chunks']) == (b'ef', 2)
    assert threads[0] is not threading.main_thread()


def _silent_server() -> AdareVMServer:
    server = AdareVMServer()

    async def send_event(websocket, event_type, data):
        pass

    server.send_event = send_event
    return server


@pytest.mark.asyncio
async def test_pull_file_chunk_results(tmp_path):
    server = _silent_server()
    (tmp_path / 'empty').touch()
    (tmp_path / 'f').write_bytes(b'abc')

    async def pull(name, index=0):
        return await server._pull_file_chunk(None, str(tmp_path / name), index)

    first = await pull('f')
    assert first['file_size'] == 3 and first['file_metadata']['filename'] == 'f'
    assert (await pull('empty'))['total_chunks'] == 1
    assert 'out of range' in (await pull('f', 1))['error']
    assert 'File not found' in (await pull('missing'))['error']
    assert (await pull('.'))['is_directory'] is True


# --- disconnect ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disconnect_during_a_tool_call_leaves_no_state_behind(agent, connect):
    server, _ = agent
    async with connect() as ws:
        await Client(ws).send('i', 'idle', duration=60)
        await _wait_until(lambda: server.running_tasks)
    await _wait_until(lambda: not server.running_tasks)
    await asyncio.sleep(0.1)  # let the connection handler finish

    assert not server.clients
    assert not server.client_tasks


# --- testfunction uploads -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_second_upload_replaces_the_loaded_testfunctions(agent, connect):
    server, _ = agent
    async with connect() as ws:
        client = Client(ws)
        await client.call('upload_testfunctions', testfunctions_data=_archive(word='old'))
        assert (await client.run_test('demo.nap'))['details'] == ['old']
        first_dir = server.testfunctions_dir

        await client.call('upload_testfunctions', testfunctions_data=_archive(word='new'))
        assert (await client.run_test('demo.nap'))['details'] == ['new']
        assert not first_dir.exists()

        await client.call('upload_testfunctions', testfunctions_data=_archive(name='other', collection='more'))
        assert (await client.run_test('more.other'))['status'] == 'SUCCESS'
        assert (await client.run_test('demo.nap'))['status'] == 'ERROR'


@pytest.mark.asyncio
async def test_a_rejected_upload_keeps_the_previous_testfunctions(agent, connect):
    async with connect() as ws:
        client = Client(ws)
        await client.call('upload_testfunctions', testfunctions_data=_archive())
        broken = base64.b64encode(b'not a zip').decode()
        assert (await client.call('upload_testfunctions', testfunctions_data=broken))['status'] == 'error'
        assert (await client.run_test('demo.nap'))['status'] == 'SUCCESS'


@pytest.mark.asyncio
async def test_testfunctions_are_loaded_right_after_the_upload(agent, connect, tmp_path):
    marker = tmp_path / 'loaded'
    async with connect() as ws:
        await Client(ws).call(
            'upload_testfunctions',
            testfunctions_data=_archive(module_code=f'open({str(marker)!r}, "a").write("x")'),
        )
        await _wait_until(marker.exists)


@pytest.mark.asyncio
async def test_the_first_test_waits_for_the_load_in_progress_instead_of_loading_twice(agent, connect, tmp_path):
    marker = tmp_path / 'loaded'
    slow_import = f'time.sleep(0.5)\nopen({str(marker)!r}, "a").write("x")'
    async with connect() as ws:
        client = Client(ws)
        await client.call('upload_testfunctions', testfunctions_data=_archive(module_code=slow_import))
        await client.call('get_status')
        assert not marker.exists(), 'the load blocked the agent'
        assert (await client.run_test('demo.nap'))['status'] == 'SUCCESS'
    assert marker.read_text() == 'x'


@pytest.mark.asyncio
async def test_a_dependency_installed_after_the_upload_is_found_by_the_first_test(
    agent, connect, monkeypatch, tmp_path, caplog
):
    monkeypatch.syspath_prepend(str(tmp_path))
    async with connect() as ws:
        client = Client(ws)
        archive = _archive(module_code='import adare_demo_dependency')
        await client.call('upload_testfunctions', testfunctions_data=archive)
        await _wait_until(lambda: 'Testfunction module not loaded' in caplog.text)

        (tmp_path / 'adare_demo_dependency.py').touch()
        assert (await client.run_test('demo.nap'))['status'] == 'SUCCESS'


# --- logging ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_call_log_has_no_environment_values_and_no_archives(agent, connect, monkeypatch, caplog):
    monkeypatch.setattr(
        system_tools, 'execute_on_shell', lambda command, **options: {'returncode': 0, 'stdout': '', 'stderr': ''}
    )
    caplog.set_level(logging.INFO)
    archive = _archive()
    async with connect() as ws:
        client = Client(ws)
        await client.call('execute_shell', shell_command='true', shell=True, env={'API_TOKEN': 's3cr3t'})
        await client.call('upload_testfunctions', testfunctions_data=archive)

    assert 's3cr3t' not in caplog.text and 'API_TOKEN' in caplog.text
    assert "'shell_command': 'true'" in caplog.text
    assert archive[:300] not in caplog.text
