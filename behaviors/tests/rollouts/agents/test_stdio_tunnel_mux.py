"""Sequence tests for the listener tunnel's host-side state (`stdio_tunnel/mux.py`).

No transport, no container: frames go in as values, the effects the transport would have to
perform come out as values, and the frames a connection would send are recorded. Each test is one
sequence the tunnel has to get right: the ordinary life of a connection, EOF with unread data,
host close, late frames, id reuse, the byte and connection limits, and a handler cancelled
mid-transfer.
"""

import anyio
import pytest

from behaviors.rollouts.agents.containers.stdio_tunnel import framing
from behaviors.rollouts.agents.containers.stdio_tunnel.mux import (
    ConnectionState,
    Multiplexer,
    SendClose,
    StartHandler,
    TunnelConnection,
    TunnelProtocolError,
)

pytestmark = pytest.mark.anyio


class _Recorder:
    """Stands in for the transport's frame writer: keeps what the host would have sent."""

    def __init__(self) -> None:
        self.frames: list[framing.Frame] = []

    async def __call__(self, frame: framing.Frame) -> None:
        self.frames.append(frame)


def _mux(**limits: int) -> tuple[Multiplexer, _Recorder]:
    recorder = _Recorder()
    return Multiplexer(recorder, **limits), recorder


def _open(mux: Multiplexer, conn_id: int) -> TunnelConnection:
    (effect,) = mux.handle(framing.Frame(conn_id, framing.OPEN))
    assert isinstance(effect, StartHandler)
    return effect.connection


def _data(mux: Multiplexer, conn_id: int, payload: bytes) -> tuple[object, ...]:
    return tuple(mux.handle(framing.Frame(conn_id, framing.DATA, payload)))


def _close(mux: Multiplexer, conn_id: int) -> tuple[object, ...]:
    return tuple(mux.handle(framing.Frame(conn_id, framing.CLOSE)))


async def test_the_ordinary_life_of_a_connection() -> None:
    mux, recorder = _mux()
    connection = _open(mux, 1)
    assert connection.state is ConnectionState.OPEN and mux.connections == {1: connection}
    assert _data(mux, 1, b"a" * 100) == () and mux.held == 100
    assert await connection.receive(max_bytes=40) == b"a" * 40
    assert mux.held == 60, "bytes are released as the handler receives them"
    await connection.send(b"reply")
    assert recorder.frames == [framing.Frame(1, framing.DATA, b"reply")]
    assert _close(mux, 1) == () and connection.state is ConnectionState.DRAINING
    assert await connection.receive() == b"a" * 60 and mux.held == 0
    with pytest.raises(anyio.EndOfStream):
        await connection.receive()
    # The container already closed; the handler finishing needs no CLOSE sent back.
    assert mux.handler_finished(1) == ()
    assert connection.state is ConnectionState.CLOSED and mux.held == 0
    assert mux.connections == {1: connection}, "known until the transport is done with it"
    mux.forget(1)
    assert mux.connections == {}


async def test_eof_with_unread_data_is_released_when_the_handler_finishes() -> None:
    mux, _ = _mux()
    connection = _open(mux, 1)
    _data(mux, 1, b"x" * 500)
    _close(mux, 1)
    assert connection.state is ConnectionState.DRAINING and mux.held == 500
    assert mux.handler_finished(1) == ()
    assert mux.held == 0 and connection.buffered == 0


async def test_host_close_discards_the_buffer_and_tells_the_container_once() -> None:
    mux, recorder = _mux()
    connection = _open(mux, 1)
    _data(mux, 1, b"x" * 300)
    await connection.aclose()
    assert connection.state is ConnectionState.CLOSING and mux.held == 0
    assert recorder.frames == [framing.Frame(1, framing.CLOSE)]
    with pytest.raises(anyio.EndOfStream):
        await connection.receive()
    with pytest.raises(anyio.ClosedResourceError):
        await connection.send(b"too late")
    await connection.aclose()
    assert len(recorder.frames) == 1, "closing twice tells the container once"
    assert mux.handler_finished(1) == () and connection.state is ConnectionState.CLOSED


async def test_a_handler_that_returns_without_closing_gets_the_container_told() -> None:
    mux, _ = _mux()
    connection = _open(mux, 1)
    _data(mux, 1, b"x" * 10)
    assert mux.handler_finished(1) == (SendClose(1),)
    assert connection.state is ConnectionState.CLOSED and mux.held == 0
    # While that CLOSE is still the transport's to send, the id keeps its slot.
    assert mux.connections == {1: connection}
    mux.forget(1)
    assert mux.connections == {}


async def test_late_frames_for_a_closing_or_forgotten_id_are_dropped() -> None:
    mux, _ = _mux()
    connection = _open(mux, 1)
    await connection.aclose()
    assert _data(mux, 1, b"late") == () and mux.held == 0 and connection.buffered == 0
    assert _close(mux, 1) == () and connection.state is ConnectionState.CLOSING
    mux.handler_finished(1)
    assert _data(mux, 1, b"later still") == () and _close(mux, 1) == ()
    mux.forget(1)
    assert _data(mux, 1, b"after it was forgotten") == () and _close(mux, 1) == ()
    assert _data(mux, 9, b"never opened") == () and _close(mux, 9) == ()
    assert mux.held == 0 and mux.connections == {}


async def test_data_after_the_containers_own_close_is_dropped() -> None:
    mux, _ = _mux()
    connection = _open(mux, 1)
    _close(mux, 1)
    assert _data(mux, 1, b"after close") == ()
    assert mux.held == 0 and connection.buffered == 0
    with pytest.raises(anyio.EndOfStream):
        await connection.receive()


async def test_reusing_an_id_is_a_violation_until_the_transport_has_forgotten_it() -> None:
    mux, _ = _mux()
    first = _open(mux, 1)
    _close(mux, 1)  # the container is done with it, but the handler still runs
    with pytest.raises(TunnelProtocolError, match="reopened connection 1"):
        mux.handle(framing.Frame(1, framing.OPEN))
    mux.handler_finished(1)
    with pytest.raises(TunnelProtocolError, match="reopened connection 1"):
        mux.handle(framing.Frame(1, framing.OPEN))  # its CLOSE may still be on its way out
    mux.forget(1)
    second = _open(mux, 1)
    assert second is not first and second.state is ConnectionState.OPEN


async def test_byte_limits_close_the_offender_and_drop_the_frame() -> None:
    mux, _ = _mux(per_connection_bytes=1000, total_bytes=1500)
    first = _open(mux, 1)
    assert _data(mux, 1, b"a" * 900) == () and mux.held == 900
    second = _open(mux, 2)
    assert _data(mux, 2, b"b" * 700) == (SendClose(2),), "over the tunnel's total"
    assert second.state is ConnectionState.CLOSING and mux.held == 900
    third = _open(mux, 3)
    assert _data(mux, 3, b"c" * 1001) == (SendClose(3),), "over its own limit"
    assert third.state is ConnectionState.CLOSING and mux.held == 900
    assert first.state is ConnectionState.OPEN
    assert await first.receive(max_bytes=1000) == b"a" * 900, "the innocent connection is intact"
    with pytest.raises(anyio.EndOfStream):
        await second.receive()


async def test_connection_limit_refuses_without_tracking() -> None:
    mux, _ = _mux(max_connections=2)
    _open(mux, 1)
    _open(mux, 2)
    assert tuple(mux.handle(framing.Frame(3, framing.OPEN))) == (SendClose(3),)
    assert 3 not in mux.connections
    assert _data(mux, 3, b"for a refused connection") == () and mux.held == 0
    assert mux.handler_finished(1) == (SendClose(1),)
    # A finished handler whose CLOSE has not gone out yet still occupies its slot: a peer that
    # stops reading cannot make the host pile up connections behind blocked closes.
    assert tuple(mux.handle(framing.Frame(3, framing.OPEN))) == (SendClose(3),)
    mux.forget(1)
    assert isinstance(_open(mux, 3), TunnelConnection), "room again once the transport is done"


async def test_empty_and_tiny_frames_cost_exactly_their_bytes() -> None:
    mux, _ = _mux()
    connection = _open(mux, 1)
    for _ in range(1000):
        assert _data(mux, 1, b"") == ()
    assert mux.held == 0 and connection.buffered == 0
    for _ in range(50_000):
        _data(mux, 1, b"x")
    assert connection.buffered == 50_000 and mux.held == 50_000, "one buffer, not 50k entries"
    assert await connection.receive(max_bytes=100) == b"x" * 100 and mux.held == 49_900
    assert await connection.receive(max_bytes=100_000) == b"x" * 49_900 and mux.held == 0


async def test_unknown_frame_kinds_end_the_tunnel() -> None:
    mux, _ = _mux()
    with pytest.raises(TunnelProtocolError, match="unexpected frame kind 4"):
        mux.handle(framing.Frame(0, framing.READY))  # only valid once, before the tunnel serves
    with pytest.raises(TunnelProtocolError, match="unexpected frame kind 9"):
        mux.handle(framing.Frame(1, 9))


async def test_a_cancelled_handler_releases_what_it_held_and_owed() -> None:
    mux, recorder = _mux()
    busy = _open(mux, 1)
    _data(mux, 1, b"x" * 4000)
    idle = _open(mux, 2)
    received: list[bytes] = []

    async def read_some_then_stall() -> None:
        received.append(await busy.receive(max_bytes=1000))
        await anyio.sleep_forever()

    async def wait_for_data() -> None:
        await idle.receive()  # blocks on an empty buffer until cancelled

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(read_some_then_stall)
        task_group.start_soon(wait_for_data)
        await anyio.sleep(0.01)
        assert received == [b"x" * 1000] and mux.held == 3000
        task_group.cancel_scope.cancel()
    # The transport asks the same question however a handler ended; on a failure or a
    # cancellation it skips the send it is told about and lets the error through instead.
    assert mux.handler_finished(1) == (SendClose(1),) and mux.held == 0
    assert mux.handler_finished(2) == (SendClose(2),)
    mux.forget(1)
    mux.forget(2)
    assert mux.connections == {}
    assert busy.state is ConnectionState.CLOSED and idle.state is ConnectionState.CLOSED
    assert recorder.frames == [], "the CLOSE is the transport's to send, after the handler"
