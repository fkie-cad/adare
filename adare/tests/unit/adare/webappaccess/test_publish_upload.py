"""Publishing a run: a large upload on a slow line is not cut off by the timeout for lookups."""

import json
import threading
import time
from contextlib import nullcontext
from email import message_from_bytes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

import adare.config.server as config_server
from adare.webappaccess import api_client
from adare.webappaccess.exceptions import ApiConnectionError

pytestmark = pytest.mark.unit


class SlowServer(BaseHTTPRequestHandler):
    """Reads the body with pauses, then takes a while to answer."""

    pause, answer_after = 0.0, 0.0
    received: dict = {}

    def do_POST(self):
        left, body = int(self.headers['Content-Length']), b''
        while left:
            part = self.rfile.read(min(left, 400_000))
            left -= len(part)
            body += part
            time.sleep(self.pause)
        time.sleep(self.answer_after)
        parts = message_from_bytes(b'Content-Type: ' + self.headers['Content-Type'].encode() + b'\r\n\r\n' + body)
        type(self).received = {
            part.get_param('name', header='content-disposition'): part.get_payload(decode=True)
            for part in parts.get_payload()
        }
        self.send_response(201)
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, *args):
        pass


TIMEOUT = 1.5  # shorter, and a pause of a busy computer fails the tests


@pytest.fixture
def publish(monkeypatch, tmp_path):
    server = ThreadingHTTPServer(('127.0.0.1', 0), SlowServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log_file = tmp_path / 'big.log'
    log_file.write_bytes(b'x' * 12_000_000)
    api = SimpleNamespace(serialize_run_by_ulid=lambda ulid: ({'id': ulid}, {'log': log_file}))
    monkeypatch.setattr(api_client, 'SerializeApi', lambda path: nullcontext(api))
    monkeypatch.setattr(config_server, 'PUBLISH_RUN_URL', f'http://127.0.0.1:{server.server_port}/')
    monkeypatch.setattr(config_server, 'TIMEOUT_SECONDS', TIMEOUT)
    monkeypatch.setattr(config_server, 'TRANSFER_TIMEOUT', (TIMEOUT, TIMEOUT))
    monkeypatch.setattr(SlowServer, 'answer_after', 0.0)
    client = api_client.ApiClient.__new__(api_client.ApiClient)
    monkeypatch.setattr(client, '_get_auth_header', lambda: {'Authorization': 'Token t'}, raising=False)
    yield lambda: client.publish_experiment_run('RUN', tmp_path)
    server.shutdown()
    server.server_close()


def test_an_upload_may_take_longer_than_the_timeout(publish, monkeypatch):
    monkeypatch.setattr(SlowServer, 'pause', 0.1)  # 30 times
    started = time.monotonic()
    assert publish() == {'ok': True}
    assert time.monotonic() - started > 1.5 * TIMEOUT
    assert len(SlowServer.received['log']) == 12_000_000
    assert json.loads(SlowServer.received['metadata']) == {'id': 'RUN'}


def test_the_server_gets_time_to_store_a_large_upload(publish, monkeypatch):
    monkeypatch.setattr(SlowServer, 'answer_after', TIMEOUT + 0.7)  # of 2.4 s more for 12 MB
    assert publish() == {'ok': True}


def test_a_server_that_never_answers_is_still_an_error(publish, monkeypatch):
    monkeypatch.setattr(config_server, 'UPLOAD_BYTES_PER_SECOND', 10**9)
    monkeypatch.setattr(SlowServer, 'answer_after', TIMEOUT + 1)
    with pytest.raises(ApiConnectionError, match='timed out'):
        publish()


def test_the_timeout_grows_from_the_transfer_timeout():
    assert config_server.upload_timeout(0) == config_server.TRANSFER_TIMEOUT
    connect, read = config_server.TRANSFER_TIMEOUT
    assert config_server.upload_timeout(500_000_000) == (connect, read + 100)
