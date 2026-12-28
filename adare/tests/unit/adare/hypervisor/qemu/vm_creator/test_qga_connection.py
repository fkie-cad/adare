"""A guest agent that drops what arrives while it opens its side of the channel again."""

import json
import socket
import tempfile
import threading
from pathlib import Path

import pytest

from adare.hypervisor.qemu.vm_creator import qga_utils

pytestmark = pytest.mark.unit


@pytest.fixture
def agent(monkeypatch):
    """Serve ``script``: per received line, the lines to answer with (None: the agent lost it)."""
    monkeypatch.setattr(qga_utils, '_SYNC_AGAIN', 0.05)
    received = []
    with tempfile.TemporaryDirectory(prefix='qga') as folder, socket.socket(socket.AF_UNIX) as server:
        path = Path(folder) / 'a.sock'
        server.bind(str(path))
        server.listen()

        def serve(answers):
            connection, _ = server.accept()
            with connection, connection.makefile('rw') as channel:
                for line in channel:
                    received.append(json.loads(line))
                    for reply in answers(received[-1], len(received)) or []:
                        channel.write(json.dumps(reply) + '\n')
                    channel.flush()

        def start(answers):
            threading.Thread(target=serve, args=(answers,), daemon=True).start()
            return path, received

        yield start


def test_a_lost_first_message_is_sent_again(agent):
    def answers(command, count):
        if count == 1:
            return None
        if command['execute'] == 'guest-sync':
            return [{'return': command['arguments']['id']}]
        return [{'return': {'exited': True}}]

    path, received = agent(answers)
    assert qga_utils._command(path, 'guest-exec-status', {'pid': 7}, timeout=5) == {'exited': True}
    assert [command['execute'] for command in received] == ['guest-sync', 'guest-sync', 'guest-exec-status']


def test_answers_to_an_earlier_connection_are_skipped(agent):
    def answers(command, count):
        if command['execute'] == 'guest-sync':
            return [{'return': {'pid': 1}}, {'error': {'desc': 'old'}}, {'return': command['arguments']['id']}]
        return [{'return': {'pid': 2}}]

    path, _ = agent(answers)
    assert qga_utils._command(path, 'guest-exec', {}, timeout=5) == {'pid': 2}


def test_an_agent_that_never_answers_is_an_error(agent):
    path, received = agent(lambda command, count: None)
    with pytest.raises(qga_utils.QgaError, match='guest-ping transport error'):
        qga_utils._command(path, 'guest-ping', timeout=0.3)
    assert len(received) > 2
    assert {command['execute'] for command in received} == {'guest-sync'}


def test_no_socket_is_an_error():
    with pytest.raises(qga_utils.QgaError, match='Could not connect'):
        qga_utils._command(Path('/nonexistent/a.sock'), 'guest-ping')
