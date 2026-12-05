"""Unit tests for the multiplexing frame codec, including drift from the injected script."""

import importlib

import anyio
import anyio.abc
import pytest

from behaviors.rollouts.agents.containers.stdio_tunnel import framing

pytestmark = pytest.mark.anyio


class _ChunkedReceiveStream(anyio.abc.ByteReceiveStream):
    """Delivers `data` in fixed-size pieces to exercise frame reassembly across boundaries."""

    def __init__(self, data: bytes, piece: int) -> None:
        self._data = data
        self._piece = piece
        self._pos = 0

    async def receive(self, max_bytes: int = 65536) -> bytes:
        if self._pos >= len(self._data):
            raise anyio.EndOfStream
        size = min(self._piece, max_bytes, len(self._data) - self._pos)
        chunk = self._data[self._pos : self._pos + size]
        self._pos += size
        return chunk

    async def aclose(self) -> None:
        return None


async def test_reader_reassembles_across_chunk_boundaries() -> None:
    wire = framing.encode_frame(framing.Frame(1, framing.DATA, b"hello")) + framing.encode_frame(
        framing.Frame(2, framing.OPEN)
    )
    reader = framing.FrameReader(_ChunkedReceiveStream(wire, piece=1))
    assert await reader.read_frame() == framing.Frame(1, framing.DATA, b"hello")
    assert await reader.read_frame() == framing.Frame(2, framing.OPEN, b"")
    with pytest.raises(anyio.EndOfStream):
        await reader.read_frame()


async def test_reader_rejects_an_oversized_frame_before_buffering_it() -> None:
    packer = framing._HEADER  # pyright: ignore[reportPrivateUsage]
    header = packer.pack(1, framing.DATA, framing.MAX_FRAME_PAYLOAD + 1)
    reader = framing.FrameReader(_ChunkedReceiveStream(header + b"x" * 64, piece=64))
    with pytest.raises(framing.FrameTooLargeError):
        await reader.read_frame()
    # Nothing past the header was consumed: the cap fired on the declared length alone.
    assert len(reader._buffer) <= framing.HEADER_SIZE + 64  # pyright: ignore[reportPrivateUsage]


async def test_writer_splits_a_payload_over_the_cap() -> None:
    sent: list[bytes] = []

    class _Sink(anyio.abc.ByteSendStream):
        async def send(self, item: bytes) -> None:
            sent.append(item)

        async def send_eof(self) -> None:
            return None

        async def aclose(self) -> None:
            return None

    await framing.FrameWriter(_Sink()).write(
        framing.Frame(3, framing.DATA, b"z" * (framing.MAX_FRAME_PAYLOAD + 5))
    )
    assert len(sent) == 2
    reader = framing.FrameReader(_ChunkedReceiveStream(b"".join(sent), piece=1 << 20))
    first = await reader.read_frame()
    second = await reader.read_frame()
    assert len(first.payload) == framing.MAX_FRAME_PAYLOAD and len(second.payload) == 5


async def test_reader_gives_up_on_a_payload_that_stalls() -> None:
    class _StallingStream(anyio.abc.ByteReceiveStream):
        def __init__(self, first: bytes) -> None:
            self._first: bytes | None = first

        async def receive(self, max_bytes: int = 65536) -> bytes:
            if self._first is not None:
                first, self._first = self._first, None
                return first
            await anyio.sleep_forever()
            raise AssertionError("unreachable")

        async def aclose(self) -> None:
            return None

    header = framing._HEADER.pack(1, framing.DATA, 10)  # pyright: ignore[reportPrivateUsage]
    reader = framing.FrameReader(_StallingStream(header + b"abc"), payload_timeout_s=0.2)
    with pytest.raises(framing.FrameStalledError):
        await reader.read_frame()


async def test_reader_raises_on_truncated_frame() -> None:
    truncated = framing.encode_frame(framing.Frame(1, framing.DATA, b"abc"))[:-1]
    reader = framing.FrameReader(_ChunkedReceiveStream(truncated, piece=64))
    with pytest.raises(anyio.EndOfStream):
        await reader.read_frame()


def test_injected_script_framing_matches() -> None:
    """The stdlib listener script duplicates the framing; guard against the two drifting apart."""
    script = importlib.import_module(
        "behaviors.rollouts.agents.containers.stdio_tunnel._listener_script"
    )
    assert (script.OPEN, script.DATA, script.CLOSE, script.READY) == (
        framing.OPEN,
        framing.DATA,
        framing.CLOSE,
        framing.READY,
    )
    header = script._HEADER  # pyright: ignore[reportPrivateUsage]
    wire = framing.encode_frame(framing.Frame(7, framing.DATA, b"xy"))
    assert header.unpack_from(wire) == (7, framing.DATA, 2)
    assert header.size == framing.HEADER_SIZE
