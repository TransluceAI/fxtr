"""Host→container TCP tunnel over exec stdio: reach a server listening *inside* a container.

Some interaction channels are HTTP servers the harness runs inside its container (e.g. OpenCode's
`opencode serve`); the host-side client needs a TCP path to that port. Publishing container ports
doesn't fit: ports must be declared at container-create time (before the harness is consulted),
`network_mode: none` forbids publishing entirely, and a service behind an egress sidecar shares
the sidecar's network namespace where port options don't apply. This tunnel instead reuses the
one primitive every provider already offers — `Container.open_stream()` — so it works across
providers and network layouts: the host accepts TCP connections on a loopback port and bridges each
one to a small stdlib-only dialer process (`_dialer_script.py`, run as `python3 -c <source>`)
started inside the container, which connects to the target port and pumps bytes both ways.

It is the direction-inverse of the sibling listener tunnel (`listener.py`): that tunnels
container-initiated connections out to the host; this tunnels host-initiated connections in. Unlike
the listener there is no multiplexing — one exec stream per TCP connection (a few tens of
milliseconds per `docker exec`) — which is fine for the HTTP-client usage this exists for
(connection keep-alive means a handful of connections per session, plus a long-lived SSE stream).
"""

import functools
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import anyio.abc
from anyio.abc import SocketAttribute

from behaviors.rollouts.agents.containers.errors import ContainerError, only_exception
from behaviors.rollouts.agents.containers.interfaces import Container
from behaviors.rollouts.agents.containers.pysource import strip_python_source

_SCRIPT_PATH = Path(__file__).with_name("_dialer_script.py")


def read_dialer_script_source() -> str:
    """Return the source of the injected container-side dialer script."""
    return _SCRIPT_PATH.read_text(encoding="utf-8")


@functools.lru_cache(maxsize=1)
def dialer_script_source() -> str:
    """The dialer script as it travels to a container: stripped, a kilobyte in the command line."""
    return strip_python_source(read_dialer_script_source())


def _sole_bound_port(listener: anyio.abc.Listener[anyio.abc.SocketStream]) -> int:
    """Return the single port a TCP listener bound to (rejects ambiguous multi-port binds)."""
    sub = getattr(listener, "listeners", None)
    candidates = list(sub) if sub is not None else [listener]
    ports = {c.extra(SocketAttribute.local_port) for c in candidates}
    if len(ports) != 1:
        raise ContainerError(f"expected a single bound TCP port, got {sorted(ports)}")
    return next(iter(ports))


async def _pump_host_to_container(
    client: anyio.abc.SocketStream, stream: anyio.abc.ByteStream
) -> None:
    """Relay client→container bytes; a client EOF becomes stdin EOF on the dialer (which the
    dialer turns into a TCP half-close, letting the in-container server finish its response)."""
    try:
        while True:
            data = await client.receive()
            await stream.send(data)
    except anyio.EndOfStream:
        try:
            await stream.send_eof()
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            pass
    except (anyio.ClosedResourceError, anyio.BrokenResourceError):
        pass


async def _pump_container_to_host(
    stream: anyio.abc.ByteStream,
    client: anyio.abc.SocketStream,
    pumps: anyio.abc.TaskGroup,
) -> None:
    """Relay container→client bytes; when the in-container side ends the connection, tear the
    whole bridge down (cancelling a host→container pump still waiting on a keep-alive client)."""
    try:
        while True:
            data = await stream.receive()
            await client.send(data)
    except (anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError):
        pass
    finally:
        pumps.cancel_scope.cancel()


@asynccontextmanager
async def open_container_port_tunnel(
    container: Container,
    port: int,
    *,
    container_host: str = "127.0.0.1",
    python: str = "python3",
) -> AsyncGenerator[int]:
    """Expose `container_host:port` (as seen from inside `container`) on a host loopback port.

    Yields the bound host port; for the duration of the context, every TCP connection to
    `127.0.0.1:{host_port}` on the host is bridged to a fresh in-container dialer process
    connecting to the target. A dial the in-container server refuses surfaces as a connection
    that closes immediately (the dialer's diagnostic goes to the exec stream's stderr).

    The accept loop runs in a task group around the block, which would deliver anything raised
    in the block inside an exception group. A group holding one exception is unwrapped here, so
    the block's own error comes out as itself; a group of several is raised as it is.

    The image must have `python3`.
    """
    # `-I` as for the listener: the working directory must not shadow the stdlib modules the
    # dialer imports, and the container's `PYTHON*` variables must not steer it.
    command = [python, "-I", "-c", dialer_script_source(), str(port), container_host]
    listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)

    async def handle(client: anyio.abc.SocketStream) -> None:
        async with client:
            stream = await container.open_stream(list(command))
            try:
                async with anyio.create_task_group() as pumps:
                    pumps.start_soon(_pump_host_to_container, client, stream)
                    pumps.start_soon(_pump_container_to_host, stream, client, pumps)
            finally:
                with anyio.CancelScope(shield=True):
                    await stream.aclose()

    only: BaseException | None = None
    try:
        bound_port = _sole_bound_port(listener)
        try:
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(lambda: listener.serve(handle, task_group))
                try:
                    yield bound_port
                finally:
                    task_group.cancel_scope.cancel()
        except BaseExceptionGroup as group:
            only = only_exception(group)
            if only is None:
                raise
        if only is not None:  # raised outside the handler, so the group isn't its context
            raise only
    finally:
        with anyio.CancelScope(shield=True):
            await listener.aclose()
