"""Unit tests for the host→container port tunnel (`containers/stdio_tunnel/dialer.py`).

Runs the injected dialer script as a host subprocess via `LocalProcessContainer`, so the whole
bridge — host TCP listener → per-connection dialer process → target TCP server — is exercised
without Docker; a real container's path is the provider contract suite's
(`provider_contract.check_tunnel_reaches_in_container_server`).
"""

import ast
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import anyio.abc
import pytest
from anyio.abc import SocketAttribute

from behaviors.rollouts.agents.containers import ContainerError
from behaviors.rollouts.agents.containers.pysource import strip_python_source
from behaviors.rollouts.agents.containers.stdio_tunnel.dialer import (
    open_container_port_tunnel,
    read_dialer_script_source,
)

from .proxy_fakes import LocalProcessContainer

pytestmark = pytest.mark.anyio


# --- Dialer script stripping -----------------------------------------------------------------


def test_stripped_dialer_is_valid_python() -> None:
    ast.parse(strip_python_source(read_dialer_script_source()))


# --- Bridge behavior over a local subprocess dialer -------------------------------------------


@asynccontextmanager
async def _running_tcp_server(
    handler_kind: str,
) -> AsyncGenerator[int]:
    """A loopback TCP server; `handler_kind` picks the per-connection behavior."""

    async def echo(client: anyio.abc.SocketStream) -> None:
        async with client:
            try:
                while True:
                    await client.send(await client.receive())
            except (anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError):
                pass

    async def respond_after_eof(client: anyio.abc.SocketStream) -> None:
        # HTTP-shaped: read the full request (to EOF), then answer — exercising half-close.
        async with client:
            received = bytearray()
            try:
                while True:
                    received.extend(await client.receive())
            except anyio.EndOfStream:
                pass
            await client.send(b"got:" + bytes(received))

    handler = {"echo": echo, "respond_after_eof": respond_after_eof}[handler_kind]
    listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    port = listener.listeners[0].extra(SocketAttribute.local_port)
    async with anyio.create_task_group() as task_group:
        task_group.start_soon(lambda: listener.serve(handler, task_group))
        try:
            yield port
        finally:
            task_group.cancel_scope.cancel()
    await listener.aclose()


@asynccontextmanager
async def _tunnel_to(port: int, cwd: Path | None = None) -> AsyncGenerator[int]:
    async with open_container_port_tunnel(
        LocalProcessContainer(cwd=cwd), port, python=sys.executable
    ) as host_port:
        yield host_port


async def test_dialer_is_not_shadowed_by_modules_in_the_working_directory(tmp_path: Path) -> None:
    for name in ("socket", "sys", "select"):
        (tmp_path / f"{name}.py").write_text("raise ImportError('shadowed by the task repo')\n")
    async with (
        _running_tcp_server("echo") as target_port,
        _tunnel_to(target_port, cwd=tmp_path) as host_port,
    ):
        client = await anyio.connect_tcp("127.0.0.1", host_port)
        async with client:
            await client.send(b"isolated")
            assert await client.receive() == b"isolated"


async def test_round_trip_through_the_tunnel() -> None:
    async with (
        _running_tcp_server("echo") as target_port,
        _tunnel_to(target_port) as host_port,
    ):
        client = await anyio.connect_tcp("127.0.0.1", host_port)
        async with client:
            await client.send(b"hello through the bridge")
            assert await client.receive() == b"hello through the bridge"
            await client.send(b"second write, same connection")
            assert await client.receive() == b"second write, same connection"


async def test_client_eof_becomes_half_close() -> None:
    """The server must still be able to respond after the client finishes sending."""
    async with (
        _running_tcp_server("respond_after_eof") as target_port,
        _tunnel_to(target_port) as host_port,
    ):
        client = await anyio.connect_tcp("127.0.0.1", host_port)
        async with client:
            await client.send(b"request-body")
            await client.send_eof()
            received = bytearray()
            try:
                while True:
                    received.extend(await client.receive())
            except anyio.EndOfStream:
                pass
            assert bytes(received) == b"got:request-body"


async def test_concurrent_connections_stay_separate() -> None:
    async with (
        _running_tcp_server("echo") as target_port,
        _tunnel_to(target_port) as host_port,
    ):
        first = await anyio.connect_tcp("127.0.0.1", host_port)
        second = await anyio.connect_tcp("127.0.0.1", host_port)
        async with first, second:
            await first.send(b"first")
            await second.send(b"second")
            assert await second.receive() == b"second"
            assert await first.receive() == b"first"


async def test_refused_dial_surfaces_as_closed_connection() -> None:
    # Grab a loopback port that nothing listens on by binding and immediately closing it.
    probe = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    dead_port = probe.listeners[0].extra(SocketAttribute.local_port)
    await probe.aclose()

    async with _tunnel_to(dead_port) as host_port:
        client = await anyio.connect_tcp("127.0.0.1", host_port)
        async with client:
            with anyio.fail_after(10):
                with pytest.raises(anyio.EndOfStream):
                    while True:
                        await client.receive()


async def test_tunnel_port_is_freed_on_exit() -> None:
    async with _running_tcp_server("echo") as target_port:
        async with _tunnel_to(target_port) as host_port:
            pass
        listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=host_port)
        await listener.aclose()


async def test_an_error_raised_in_the_block_leaves_as_itself() -> None:
    # The accept loop's task group would deliver it inside an exception group.
    async with _running_tcp_server("echo") as target_port:
        with pytest.raises(ContainerError, match="from the block") as raised:
            async with _tunnel_to(target_port):
                raise ContainerError("from the block")
    assert not isinstance(raised.value.__context__, BaseExceptionGroup)
