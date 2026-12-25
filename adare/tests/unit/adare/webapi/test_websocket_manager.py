"""A browser tab that went away must not affect the other clients or the request that broadcasts."""

import pytest
from starlette.websockets import WebSocketDisconnect

from adare.webapi.websocket_manager import WebSocketManager

pytestmark = pytest.mark.unit

MESSAGE = {'type': 'pong'}


class FakeSocket:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.sent: list[dict] = []

    async def accept(self) -> None:
        pass

    async def send_json(self, message: dict) -> None:
        if self.error:
            raise self.error
        self.sent.append(message)


async def _connected(*sockets: FakeSocket) -> WebSocketManager:
    manager = WebSocketManager()
    for socket in sockets:
        await manager.connect(socket, 's1')
    return manager


# What starlette raises: the peer is gone (send fails) / this side already closed.
GONE = [WebSocketDisconnect(code=1006), RuntimeError('Cannot call "send" once a close message has been sent.')]


@pytest.mark.asyncio
@pytest.mark.parametrize('error', GONE, ids=['disconnect', 'closed'])
async def test_broadcast_skips_a_dead_client_and_forgets_it(error):
    dead, alive = FakeSocket(error), FakeSocket()
    manager = await _connected(dead, alive)

    await manager.broadcast('s1', MESSAGE)

    assert alive.sent == [MESSAGE]
    assert manager.get_connection_count('s1') == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('error', GONE, ids=['disconnect', 'closed'])
async def test_a_client_broadcast_already_forgot_can_still_disconnect(error):
    """The endpoint's ``finally`` calls disconnect() for every socket."""
    dead, alive = FakeSocket(error), FakeSocket()
    manager = await _connected(dead, alive)
    await manager.broadcast('s1', MESSAGE)

    await manager.disconnect(dead, 's1')

    assert manager.get_connection_count('s1') == 1


@pytest.mark.asyncio
async def test_the_last_disconnect_forgets_the_session():
    socket = FakeSocket()
    manager = await _connected(socket)

    await manager.disconnect(socket, 's1')
    await manager.disconnect(socket, 's1')

    assert manager.get_connection_count('s1') == 0
    assert 's1' not in manager._connections


@pytest.mark.asyncio
async def test_broadcast_without_clients_does_nothing():
    manager = WebSocketManager()

    await manager.broadcast('nobody', MESSAGE)

    assert 'nobody' not in manager._connections
