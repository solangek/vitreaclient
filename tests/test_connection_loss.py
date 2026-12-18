"""Tests for losing the connection, against a real local TCP server."""

import asyncio
import socket
import struct
from unittest.mock import patch

import pytest
import pytest_asyncio

from src.vitreaclient.client import VitreaClient
from src.vitreaclient.constants import VitreaResponse

KEY_ON = "H:N001:2:O:"
KEY_OFF = "H:N001:2:F:000"
KEEPALIVE = "P:VITREA"


class FakeBox:
    """A server that records every line and answers status requests."""

    def __init__(self):
        self.received = []
        self.connections = 0
        self.port = 0
        self._writers = []
        self._server = None

    async def start(self):
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _serve(self, reader, writer):
        self.connections += 1
        self._writers.append(writer)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                self.received.append(line.decode().strip())
                if line.startswith(b"H:NALL:G"):
                    writer.write(b"S:N001:2:O\r\n")
        except ConnectionError:
            pass

    def drop(self, reset=False):
        """Close every connection, normally or with a reset like a rebooted box."""
        for writer in self._writers:
            if reset:
                writer.get_extra_info("socket").setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
            writer.transport.abort()
        self._writers.clear()

    def stop(self, reset=False):
        self._server.close()
        self.drop(reset)


async def eventually(condition, timeout=5):
    """Wait until the condition holds."""

    async def poll():
        while not condition():
            await asyncio.sleep(0.02)

    await asyncio.wait_for(poll(), timeout)


def new_tasks(before):
    """Return the tasks started since, without the one that is asking."""
    return asyncio.all_tasks() - before - {asyncio.current_task()}


async def send(command, timeout=3):
    """Send a command that has to finish in time, whether it works or fails."""
    await asyncio.wait_for(command, timeout)


@pytest_asyncio.fixture
async def box():
    box = FakeBox()
    await box.start()
    yield box
    box.stop()


@pytest_asyncio.fixture
async def client(box):
    client = VitreaClient("127.0.0.1", box.port)
    client._reconnect_delay = 0.1
    await client.connect()
    yield client
    await asyncio.wait_for(client.disconnect(), 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("reset", [False, True], ids=["closed", "reset"])
async def test_command_after_drop_arrives(box, client, reset):
    """Commands sent before the background reconnection must reach the box."""
    events = []
    client.on(VitreaResponse.STATUS, events.append)
    box.drop(reset)
    await asyncio.sleep(0.1)

    await send(client.key_on("001", "2"))
    await send(client.key_off("001", "2"))
    await send(client.status_request())

    await eventually(lambda: events)
    assert [line for line in box.received if line in (KEY_ON, KEY_OFF)] == [KEY_ON, KEY_OFF]
    assert client.is_connected()


@pytest.mark.asyncio
async def test_keepalive_reconnects(box, client):
    """The keepalive can be the first to notice the loss, and must survive it."""
    client._keepalive.interval = 0.1
    await client._keepalive.reset()
    box.drop(reset=True)

    await eventually(lambda: box.connections == 2 and client.is_connected())
    box.received.clear()
    await eventually(lambda: box.received.count(KEEPALIVE) >= 3)
    await send(client.key_on("001", "2"))
    await eventually(lambda: KEY_ON in box.received)
    assert box.connections == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("keepalive_interval", [19, 0.1])
async def test_command_fails_while_box_is_offline(box, client, keepalive_interval):
    """A command must fail at once, and not run when the box comes back."""
    client._keepalive.interval = keepalive_interval
    await client._keepalive.reset()
    box.stop(reset=True)
    await asyncio.sleep(0.3)

    for _ in range(2):
        with pytest.raises(ConnectionError):
            await send(client.key_on("001", "2"))

    await box.start()
    await eventually(client.is_connected)
    await send(client.key_off("001", "2"))
    await eventually(lambda: KEY_OFF in box.received)
    assert KEY_ON not in box.received


@pytest.mark.asyncio
async def test_cancelled_command_keeps_reconnecting(box, client):
    """Cancelling a command must not cancel the recovery."""
    open_connection = asyncio.open_connection
    network = asyncio.Event()

    async def slow_open_connection(*args, **kwargs):
        await network.wait()
        return await open_connection(*args, **kwargs)

    with patch("asyncio.open_connection", slow_open_connection):
        box.drop()
        await asyncio.sleep(0.1)
        with pytest.raises(asyncio.TimeoutError):
            await send(client.key_on("001", "2"), timeout=1.5)
        network.set()
        await eventually(client.is_connected)


@pytest.mark.asyncio
async def test_disconnect_stops_background_reconnection(box):
    """Nothing may be left running after disconnecting during an outage."""
    before = asyncio.all_tasks()
    client = VitreaClient("127.0.0.1", box.port)
    await client.connect()
    box.stop()
    await eventually(lambda: client._is_reconnecting)

    await asyncio.wait_for(client.disconnect(), 3)

    await eventually(lambda: not new_tasks(before), timeout=1)


@pytest.mark.asyncio
async def test_disconnect_while_connecting(box):
    """A connection that completes after disconnecting must be closed."""
    before = asyncio.all_tasks()
    open_connection = asyncio.open_connection
    network = asyncio.Event()

    async def slow_open_connection(*args, **kwargs):
        await network.wait()
        return await open_connection(*args, **kwargs)

    client = VitreaClient("127.0.0.1", box.port)
    with patch("asyncio.open_connection", slow_open_connection):
        connecting = asyncio.create_task(client.connect())
        await asyncio.sleep(0.05)
        await client.disconnect()
        network.set()
        await asyncio.wait_for(connecting, 3)

    await eventually(lambda: not new_tasks(before), timeout=1)
    assert not client.is_connected()
