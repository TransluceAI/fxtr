"""Unit tests for the container→host listener tunnel (`containers/stdio_tunnel/listener.py`):
how a listener that never becomes ready is reported, and that errors leave the context as
themselves.

The injected script runs as a host subprocess via `LocalProcessContainer`, so the tunnel is
exercised over real sockets without Docker. Each connection's state machine has its own tests in
`test_stdio_tunnel_mux.py`.
"""

import sys

import anyio
import anyio.abc
import pytest
from anyio.abc import SocketAttribute

from behaviors.rollouts.agents.containers import ContainerError
from behaviors.rollouts.agents.containers.stdio_tunnel import framing
from behaviors.rollouts.agents.containers.stdio_tunnel.listener import run_in_container_listener
from behaviors.rollouts.agents.failures import AgentRunFailureKind

from .fakes import FakeContainer
from .proxy_fakes import LocalProcessContainer

pytestmark = pytest.mark.anyio


async def _free_port() -> int:
    probe = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    port = probe.listeners[0].extra(SocketAttribute.local_port)
    await probe.aclose()
    return port


async def _echo(connection: anyio.abc.ByteStream) -> None:
    async with connection:
        try:
            while True:
                await connection.send(await connection.receive())
        except anyio.EndOfStream:
            pass


class _ScriptedStream(anyio.abc.ByteStream):
    """A stream whose far end has already written `data`, and then either closed or gone quiet."""

    def __init__(self, data: bytes, *, then_eof: bool = True) -> None:
        self._data = data
        self._then_eof = then_eof
        self.closed = False

    async def receive(self, max_bytes: int = 65536) -> bytes:
        if self._data:
            chunk, self._data = self._data[:max_bytes], self._data[max_bytes:]
            return chunk
        if self._then_eof:
            raise anyio.EndOfStream
        await anyio.sleep_forever()
        raise AssertionError("unreachable")

    async def send(self, item: bytes) -> None:
        return None

    async def send_eof(self) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True


async def _start_failure(
    stream: _ScriptedStream, *, ready_timeout_s: float = 5.0
) -> ContainerError:
    with pytest.raises(ContainerError) as raised:
        async with run_in_container_listener(
            _echo, FakeContainer(stream=stream), inner_port=8971, ready_timeout_s=ready_timeout_s
        ):
            raise AssertionError("the block must not run")
    assert raised.value.kind is AgentRunFailureKind.PROXY_START_FAILED
    assert stream.closed
    return raised.value


async def test_a_round_trip_through_the_listener() -> None:
    port = await _free_port()
    with anyio.fail_after(30):
        async with run_in_container_listener(
            _echo,
            LocalProcessContainer(),
            inner_port=port,
            bind_host="127.0.0.1",
            python=sys.executable,
        ) as inner_port:
            client = await anyio.connect_tcp("127.0.0.1", inner_port)
            async with client:
                await client.send(b"through the tunnel")
                assert await client.receive() == b"through the tunnel"


async def test_a_listener_that_exits_before_ready_is_a_start_failure() -> None:
    # The address cannot be bound, so the script dies with a traceback on stderr and nothing on
    # stdout: the same end of stream an image without `python3` gives.
    with anyio.fail_after(30):
        with pytest.raises(ContainerError, match="ended before it was ready") as raised:
            async with run_in_container_listener(
                _echo,
                LocalProcessContainer(),
                inner_port=await _free_port(),
                bind_host="256.0.0.1",
                python=sys.executable,
            ):
                raise AssertionError("the block must not run")
    assert raised.value.kind is AgentRunFailureKind.PROXY_START_FAILED
    assert raised.value.exec_client_exit_code == 1


async def test_output_that_is_not_a_ready_frame_is_a_start_failure() -> None:
    # Text read as a frame header declares an absurd payload length.
    error = await _start_failure(_ScriptedStream(b"sh: python3: not found\n"))
    assert "other than READY" in str(error)
    open_first = framing.encode_frame(framing.Frame(1, framing.OPEN))
    error = await _start_failure(_ScriptedStream(open_first))
    assert f"frame kind {framing.OPEN} before READY" in str(error)
    error = await _start_failure(_ScriptedStream(b"", then_eof=False), ready_timeout_s=0.05)
    assert "did not become ready in time" in str(error)


async def test_an_error_raised_in_the_block_leaves_as_itself() -> None:
    # The tunnel's task group would deliver it inside an exception group, which an
    # `except ContainerError` around the block does not catch.
    ready = _ScriptedStream(framing.encode_frame(framing.Frame(0, framing.READY)), then_eof=False)
    with pytest.raises(ContainerError, match="from the block") as raised:
        async with run_in_container_listener(_echo, FakeContainer(stream=ready), inner_port=8971):
            raise ContainerError("from the block")
    assert not isinstance(raised.value.__context__, BaseExceptionGroup)
    assert ready.closed


async def test_a_tunnel_that_breaks_under_the_block_is_one_classified_error() -> None:
    ready_then_eof = _ScriptedStream(framing.encode_frame(framing.Frame(0, framing.READY)))
    with pytest.raises(ContainerError, match="tunnel broke") as raised:
        async with run_in_container_listener(
            _echo, FakeContainer(stream=ready_then_eof), inner_port=8971
        ):
            await anyio.sleep_forever()
    assert raised.value.kind is AgentRunFailureKind.PROXY_CHANNEL_LOST


async def test_a_handler_that_raises_ends_the_tunnel_with_its_error() -> None:
    async def broken(connection: anyio.abc.ByteStream) -> None:
        raise ValueError("handler bug")

    frames = framing.encode_frame(framing.Frame(0, framing.READY)) + framing.encode_frame(
        framing.Frame(1, framing.OPEN)
    )
    with anyio.fail_after(10):
        with pytest.raises(ValueError, match="handler bug"):
            async with run_in_container_listener(
                broken, FakeContainer(stream=_ScriptedStream(frames, then_eof=False)), inner_port=1
            ):
                await anyio.sleep_forever()
