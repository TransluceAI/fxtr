"""Host-side state of one listener tunnel, kept apart from the transport.

The in-container listener multiplexes many TCP connections over one frame stream (`framing.py`).
This module holds what the host knows about those connections and decides what each frame means;
it performs no I/O. Frames come in as values (`Multiplexer.handle`), the effects the transport
must perform come out as values (`StartHandler`, `SendClose`), and the byte stream a handler reads
and writes (`TunnelConnection`) reaches the transport only through the `send_frame` coroutine the
multiplexer is given. Every transition is therefore testable with a list of frames.

A connection's state names which side is still open:

    OPEN      both sides open; a handler is running
    DRAINING  the container closed its side; the handler may still read what arrived before
    CLOSING   the host closed its side (the handler closed it, a limit was crossed, or the
              handler returned without closing); late frames from the container are dropped
    CLOSED    the handler has finished; the id is forgotten

What the tunnel holds is the bytes the container sent that no handler has consumed yet, and
`Multiplexer.held` is exactly the sum of the connections' buffers: a byte is charged when it is
buffered and released when a handler receives it or the buffer is discarded (host close, handler
finished). A frame that would take a connection over `MAX_BUFFERED_BYTES` or the tunnel over
`MAX_TOTAL_BUFFERED_BYTES` closes that connection and is dropped, not held. An id is known, and
counted against `MAX_CONNECTIONS`, from its OPEN until the transport is done with it: the handler
has finished (`handler_finished`) and any CLOSE it still owed the container has been sent
(`forget`). An OPEN for a known id is a protocol violation, since the old handler
could still deliver data for it. Frames for an unknown id, for a connection the host has closed,
or after the container's own CLOSE are dropped.
"""

import enum
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

import anyio
import anyio.abc

from behaviors.rollouts.agents.containers.stdio_tunnel import framing

MAX_CONNECTIONS = 256
"""Tunneled connections whose handler is still running; an OPEN beyond this is answered with
CLOSE."""
MAX_BUFFERED_BYTES = 8 * 1024 * 1024
"""Container→host bytes buffered for one connection before it is closed."""
MAX_TOTAL_BUFFERED_BYTES = 64 * 1024 * 1024
"""Container→host bytes buffered across every connection of one tunnel; the connection whose
bytes cross it is closed."""

SendFrame = Callable[[framing.Frame], Awaitable[None]]


class ConnectionState(enum.Enum):
    OPEN = "open"
    DRAINING = "draining"
    CLOSING = "closing"
    CLOSED = "closed"


class TunnelProtocolError(Exception):
    """The container side broke the tunnel protocol; the tunnel cannot go on."""


class TunnelConnection(anyio.abc.ByteStream):
    """One tunneled connection as its handler sees it: a byte stream whose inbound side is fed
    by the multiplexer and whose outbound side is a DATA frame per `send`.

    The container-side transitions (`accept`, `container_closed`, `discard`) are the
    multiplexer's to call; a handler only reads, writes and closes.
    """

    def __init__(self, conn_id: int, multiplexer: "Multiplexer", send_frame: SendFrame) -> None:
        self.conn_id = conn_id
        self.state = ConnectionState.OPEN
        self._multiplexer = multiplexer
        self._send_frame = send_frame
        self._inbound = bytearray()
        self._readable = anyio.Event()

    @property
    def buffered(self) -> int:
        """Bytes from the container the handler has not received yet."""
        return len(self._inbound)

    def accept(self, payload: bytes) -> None:
        self._inbound.extend(payload)
        self._readable.set()

    def container_closed(self) -> None:
        if self.state is ConnectionState.OPEN:
            self.state = ConnectionState.DRAINING
            self._readable.set()

    def discard(self) -> int:
        """Drop whatever is buffered; returns how many bytes that released."""
        released = len(self._inbound)
        self._inbound.clear()
        self._readable.set()
        return released

    async def receive(self, max_bytes: int = 65536) -> bytes:
        while not self._inbound:
            if self.state is not ConnectionState.OPEN:
                raise anyio.EndOfStream
            if self._readable.is_set():
                self._readable = anyio.Event()
            await self._readable.wait()
        chunk = bytes(self._inbound[:max_bytes])
        del self._inbound[:max_bytes]
        self._multiplexer.consumed(len(chunk))
        return chunk

    async def send(self, item: bytes) -> None:
        if self.state in (ConnectionState.CLOSING, ConnectionState.CLOSED):
            raise anyio.ClosedResourceError
        await self._send_frame(framing.Frame(self.conn_id, framing.DATA, item))

    async def send_eof(self) -> None:
        # HTTP responses don't half-close the connection; the full close happens in aclose().
        return None

    async def aclose(self) -> None:
        if not self._multiplexer.host_closed(self):
            return
        try:
            await self._send_frame(framing.Frame(self.conn_id, framing.CLOSE))
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            pass  # the tunnel itself is gone; there is nobody to tell about this connection


@dataclass(frozen=True)
class StartHandler:
    """A new connection: run the handler on it."""

    connection: TunnelConnection


@dataclass(frozen=True)
class SendClose:
    """Tell the container this connection is closed on the host side."""

    conn_id: int


Effect = StartHandler | SendClose


class Multiplexer:
    """The connections of one tunnel and the byte budget they share."""

    def __init__(
        self,
        send_frame: SendFrame,
        *,
        max_connections: int = MAX_CONNECTIONS,
        per_connection_bytes: int = MAX_BUFFERED_BYTES,
        total_bytes: int = MAX_TOTAL_BUFFERED_BYTES,
    ) -> None:
        self._send_frame = send_frame
        self.max_connections = max_connections
        self.per_connection_bytes = per_connection_bytes
        self.total_bytes = total_bytes
        self.connections: dict[int, TunnelConnection] = {}
        self.held = 0

    def handle(self, frame: framing.Frame) -> Sequence[Effect]:
        """Apply one container→host frame; returns what the transport must now do.

        Raises `TunnelProtocolError` for a reopened id or an unknown frame kind.
        """
        if frame.kind == framing.OPEN:
            return self._open(frame.conn_id)
        if frame.kind == framing.DATA:
            return self._data(frame.conn_id, frame.payload)
        if frame.kind == framing.CLOSE:
            connection = self.connections.get(frame.conn_id)
            if connection is not None:
                connection.container_closed()
            return ()
        raise TunnelProtocolError(
            f"unexpected frame kind {frame.kind} for connection {frame.conn_id}"
        )

    def handler_finished(self, conn_id: int) -> Sequence[Effect]:
        """The handler of `conn_id` returned or was cancelled: release what it held. A handler
        that returned without closing gets the container told. The id stays known and counted
        until `forget`, so a CLOSE the transport is still trying to send holds the slot."""
        connection = self.connections.get(conn_id)
        if connection is None:
            return ()
        tell_container = connection.state is ConnectionState.OPEN
        self.held -= connection.discard()
        connection.state = ConnectionState.CLOSED
        return (SendClose(conn_id),) if tell_container else ()

    def forget(self, conn_id: int) -> None:
        """The transport is done with `conn_id`: the id may be seen again."""
        self.connections.pop(conn_id, None)

    def host_closed(self, connection: TunnelConnection) -> bool:
        """The host is done with `connection`: discard its buffer. Returns False when it was
        already closed on this side, so a CLOSE is sent to the container once."""
        if connection.state in (ConnectionState.CLOSING, ConnectionState.CLOSED):
            return False
        connection.state = ConnectionState.CLOSING
        self.held -= connection.discard()
        return True

    def consumed(self, count: int) -> None:
        self.held -= count

    def _open(self, conn_id: int) -> Sequence[Effect]:
        if conn_id in self.connections:
            raise TunnelProtocolError(f"reopened connection {conn_id} while it is still in use")
        if len(self.connections) >= self.max_connections:
            return (SendClose(conn_id),)
        connection = TunnelConnection(conn_id, self, self._send_frame)
        self.connections[conn_id] = connection
        return (StartHandler(connection),)

    def _data(self, conn_id: int, payload: bytes) -> Sequence[Effect]:
        connection = self.connections.get(conn_id)
        if connection is None or connection.state is not ConnectionState.OPEN or not payload:
            return ()  # unknown id, host already closed, after the container's CLOSE, or empty
        over_own = connection.buffered + len(payload) > self.per_connection_bytes
        over_total = self.held + len(payload) > self.total_bytes
        if over_own or over_total:
            self.host_closed(connection)
            return (SendClose(conn_id),)
        connection.accept(payload)
        self.held += len(payload)
        return ()
