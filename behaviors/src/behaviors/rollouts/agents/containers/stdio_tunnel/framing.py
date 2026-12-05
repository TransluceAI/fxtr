"""Length-prefixed frame codec multiplexing many connections over one byte stream.

The in-container listener and the host share one bidirectional stdio channel (a
`Container.open_stream()` session) but must carry many concurrent HTTP connections over it, so
each frame is tagged with a connection id. This is a deliberately tiny yamux-like protocol — just
enough to open a connection, move bytes both ways, and close it.

Frame layout: `conn_id: u32 big-endian | kind: u8 | length: u32 big-endian | payload[length]`.

The kinds and layout are duplicated in `_listener_script.py`, which is injected into containers and
so cannot import this package; a test asserts the two definitions stay in lockstep.
"""

import struct
from dataclasses import dataclass

import anyio
import anyio.abc

OPEN = 1
"""host ← container: a new local connection was accepted (no payload)."""
DATA = 2
"""both directions: raw connection bytes."""
CLOSE = 3
"""both directions: this connection is closed (no payload)."""
READY = 4
"""host ← container: sent once, on conn 0, when the listener is bound and accepting."""

_HEADER = struct.Struct(">IBI")
HEADER_SIZE = _HEADER.size

# The length field is 32 bits; a frame declaring more than this is rejected before any of its
# payload is buffered, so a container-side process cannot make the host allocate at will. Both
# in-container scripts read their sockets 64 KiB at a time, so a legitimate frame is far smaller;
# the host-side writer splits larger payloads.
MAX_FRAME_PAYLOAD = 1024 * 1024


class FrameTooLargeError(ValueError):
    """A frame declared a payload longer than `MAX_FRAME_PAYLOAD`."""


class FrameStalledError(TimeoutError):
    """A frame's header arrived but its payload did not complete within the deadline."""


# A sender writes a frame's header and payload together, so a payload that is still incomplete
# this long after its header is a stalled or hostile peer, not a slow one. Gaps *between* frames
# are not bounded here: a tunnel is legitimately idle for as long as the run's liveness limits
# allow, so any deadline there would either duplicate them or fire on healthy runs.
DEFAULT_PAYLOAD_TIMEOUT_S = 60.0


@dataclass(frozen=True)
class Frame:
    """One multiplexed frame."""

    conn_id: int
    kind: int
    payload: bytes = b""


def encode_frame(frame: Frame) -> bytes:
    """Serialize a frame to its wire bytes."""
    if len(frame.payload) > MAX_FRAME_PAYLOAD:
        raise FrameTooLargeError(f"frame payload of {len(frame.payload)} bytes exceeds the cap")
    return _HEADER.pack(frame.conn_id, frame.kind, len(frame.payload)) + frame.payload


class FrameReader:
    """Reassembles frames from a byte stream that may deliver arbitrary chunk boundaries."""

    def __init__(
        self,
        stream: anyio.abc.ByteReceiveStream,
        *,
        payload_timeout_s: float | None = DEFAULT_PAYLOAD_TIMEOUT_S,
    ) -> None:
        self._stream = stream
        self._buffer = bytearray()
        self._payload_timeout_s = payload_timeout_s

    async def _fill(self, count: int) -> None:
        while len(self._buffer) < count:
            chunk = await self._stream.receive(65536)
            if not chunk:
                raise anyio.EndOfStream
            self._buffer.extend(chunk)

    async def read_frame(self) -> Frame:
        """Read one full frame; raises `anyio.EndOfStream` at a clean end of the byte stream,
        `FrameTooLargeError` for a frame over the payload cap (before buffering it), and
        `FrameStalledError` for a payload that does not complete within the deadline."""
        await self._fill(HEADER_SIZE)
        conn_id, kind, length = _HEADER.unpack_from(self._buffer)
        if length > MAX_FRAME_PAYLOAD:
            raise FrameTooLargeError(
                f"frame declares {length} payload bytes; the cap is {MAX_FRAME_PAYLOAD}"
            )
        del self._buffer[:HEADER_SIZE]
        if length > len(self._buffer):
            try:
                with anyio.fail_after(self._payload_timeout_s):
                    await self._fill(length)
            except TimeoutError as exc:
                raise FrameStalledError(
                    f"frame payload of {length} bytes did not complete within "
                    f"{self._payload_timeout_s}s"
                ) from exc
        payload = bytes(self._buffer[:length])
        del self._buffer[:length]
        return Frame(conn_id=conn_id, kind=kind, payload=payload)


class FrameWriter:
    """Serializes frames onto a byte stream, one whole frame at a time.

    A lock guards the send so concurrent per-connection tasks never interleave frame bytes.
    Payloads over the cap are split into several frames.
    """

    def __init__(self, stream: anyio.abc.ByteSendStream) -> None:
        self._stream = stream
        self._lock = anyio.Lock()

    async def write(self, frame: Frame) -> None:
        async with self._lock:
            payload = frame.payload
            if len(payload) <= MAX_FRAME_PAYLOAD:
                await self._stream.send(encode_frame(frame))
                return
            for start in range(0, len(payload), MAX_FRAME_PAYLOAD):
                piece = payload[start : start + MAX_FRAME_PAYLOAD]
                await self._stream.send(encode_frame(Frame(frame.conn_id, frame.kind, piece)))
