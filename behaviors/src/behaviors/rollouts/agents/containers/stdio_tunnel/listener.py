"""Host side of the container→host stdio tunnel (the *listener* direction).

For hosts a container cannot dial (a remote sandbox can't reach a laptop; a container with no
network route at all), a server is made reachable through a small process *inside* the container
that listens on `localhost` and tunnels every accepted connection out over its stdio — and that
stdio is just a `Container.open_stream()` session, the primitive every provider offers.

This module is the transport end of that tunnel: it starts `_listener_script.py` inside the
container (`python3 -I -c <stripped source>`, so nothing is written into the container and no
directory has to be writable), waits for its READY frame, then reads frames and hands each to the
`Multiplexer` in `mux.py`, which owns every connection's state and decides what a frame means;
the effects it returns (run the handler on a new connection, tell the container a connection is
closed) are performed here. The server it serves (the capture proxy) passes its connection
handler in. The *dialer* direction (host-initiated connections into the container) lives in the
sibling `dialer.py`.

Everything the container side can make the host hold is bounded: a frame's payload
(`framing.MAX_FRAME_PAYLOAD`) and the time it may take to arrive behind its header, the number of
tunneled connections whose handler is still running, and the bytes buffered for one connection and
across all of them (`mux.py`). A protocol violation (a reused connection id, an unknown frame
kind) ends the tunnel, and so does a handler that raises. A peer that stops reading cannot make
the host grow or wedge either: a write it blocks (a CLOSE a finished handler still owes, a
refusal) holds that connection's slot rather than freeing it, so nothing is admitted behind it;
a handler's error is never held behind such a write; and leaving the context, normally or on an
error, closes the exec channel before waiting for anything, so the blocked write fails at once.
"""

import functools
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import anyio.abc

from behaviors.rollouts.agents.containers.errors import ContainerError, only_exception
from behaviors.rollouts.agents.containers.exec_stream import exec_client_exit_code
from behaviors.rollouts.agents.containers.interfaces import Container
from behaviors.rollouts.agents.containers.pysource import strip_python_source
from behaviors.rollouts.agents.containers.stdio_tunnel import framing, mux
from behaviors.rollouts.agents.failures import AgentRunFailureKind

_SCRIPT_PATH = Path(__file__).with_name("_listener_script.py")
# How long to wait for the exec client of a listener that closed its output to exit, so the
# start failure can carry its exit code.
_EXIT_CODE_WAIT_S = 2.0

ConnectionHandler = Callable[[anyio.abc.ByteStream], Awaitable[None]]


def read_listener_script_source() -> str:
    """Return the source of the injected container-side listener script."""
    return _SCRIPT_PATH.read_text(encoding="utf-8")


@functools.lru_cache(maxsize=1)
def listener_script_source() -> str:
    """The listener script as it travels to a container: comments, docstrings and annotations
    stripped, so the command line carries a few kilobytes and says nothing beyond what it does."""
    return strip_python_source(read_listener_script_source())


@asynccontextmanager
async def run_in_container_listener(
    handler: ConnectionHandler,
    container: Container,
    *,
    inner_port: int,
    bind_host: str = "0.0.0.0",
    python: str = "python3",
    ready_timeout_s: float = 20.0,
) -> AsyncGenerator[int]:
    """Run the in-container listener for the duration of the context, yielding `inner_port`.

    Inside the container, traffic aimed at `localhost:{inner_port}` is delivered to `handler`,
    one call per connection, over the tunnel. The listener script runs as `python -I -c
    <source>`; nothing is installed in the container.

    `bind_host` defaults to `0.0.0.0` (see `_listener_script.py`: binding the container loopback
    from an exec'd process is broken on Docker Desktop for Mac; `0.0.0.0` avoids it and remains
    sandbox-internal). Tests running the script on the host can pass `127.0.0.1` to bind loopback.

    The tunnel's tasks run in a task group around the block, which would deliver anything
    raised in the block or by the tunnel inside an exception group. A group holding one exception
    is unwrapped here, so the errors below and the block's own come out as themselves; a group of
    several (a handler and the tunnel failing together, say) is raised as it is.

    Raises:
        ContainerError: If the listener does not announce READY within `ready_timeout_s` (it
            exited, sent something else, or stayed silent), or later breaks the tunnel (a broken
            channel, a malformed or stalled frame, a protocol violation).
    """
    # `-I` (isolated mode): `-c` puts the working directory first on `sys.path`, where a task
    # repository's `socket.py` or `threading.py` would shadow the stdlib; isolation also ignores
    # the container's `PYTHON*` variables.
    stream = await container.open_stream(
        [python, "-I", "-c", listener_script_source(), str(inner_port), bind_host]
    )
    reader = framing.FrameReader(stream, payload_timeout_s=framing.DEFAULT_PAYLOAD_TIMEOUT_S)
    writer = framing.FrameWriter(stream)
    multiplexer = mux.Multiplexer(
        writer.write,
        max_connections=mux.MAX_CONNECTIONS,
        per_connection_bytes=mux.MAX_BUFFERED_BYTES,
        total_bytes=mux.MAX_TOTAL_BUFFERED_BYTES,
    )
    shutting_down = False

    async def send_close(conn_id: int) -> None:
        try:
            await writer.write(framing.Frame(conn_id, framing.CLOSE))
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            pass  # the tunnel itself is gone; there is nobody to tell

    async def perform(effects: Sequence[mux.Effect]) -> None:
        for effect in effects:
            if isinstance(effect, mux.StartHandler):
                task_group.start_soon(serve_one, effect.connection)
            else:
                await send_close(effect.conn_id)

    async def serve_one(connection: mux.TunnelConnection) -> None:
        try:
            await handler(connection)
        except BaseException:
            # Failed or cancelled: release the slot and let the error reach the task group at
            # once. It ends the tunnel and closes the channel, which is the one thing that
            # unblocks a peer that stopped reading; telling the container this connection is
            # closed would wait on that same peer and hold the error back from ever doing so.
            multiplexer.handler_finished(connection.conn_id)
            multiplexer.forget(connection.conn_id)
            raise
        effects = multiplexer.handler_finished(connection.conn_id)
        try:
            if effects and not shutting_down:
                # The CLOSE this handler owes the container. Not bounded by time: a bound could
                # give up while the frame was still waiting for the writer, leaving the container
                # a connection it thinks is open. The slot stays counted until the frame is out,
                # and closing the channel at shutdown is what ends the wait if the peer never
                # reads again.
                with anyio.CancelScope(shield=True):
                    await perform(effects)
        finally:
            multiplexer.forget(connection.conn_id)

    async def demux() -> None:
        while True:
            try:
                frame = await reader.read_frame()
            except (anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError) as exc:
                if shutting_down:
                    break
                # The tunnel died under a live session. The listener process may still run in
                # the container, but nothing it forwards can reach us, so the session is over;
                # say so rather than surfacing the bare task-group error.
                raise ContainerError(
                    f"the in-container listener tunnel broke ({type(exc).__name__}: {exc})",
                    kind=AgentRunFailureKind.PROXY_CHANNEL_LOST,
                ) from exc
            except (framing.FrameTooLargeError, framing.FrameStalledError) as exc:
                raise ContainerError(
                    f"the in-container listener misbehaved: {exc}",
                    kind=AgentRunFailureKind.PROXY_CHANNEL_LOST,
                ) from exc
            try:
                effects = multiplexer.handle(frame)
            except mux.TunnelProtocolError as exc:
                raise ContainerError(
                    f"the in-container listener misbehaved: {exc}",
                    kind=AgentRunFailureKind.PROXY_CHANNEL_LOST,
                ) from exc
            await perform(effects)

    async def read_ready() -> None:
        try:
            with anyio.fail_after(ready_timeout_s):
                first = await reader.read_frame()
        except (framing.FrameTooLargeError, framing.FrameStalledError) as exc:
            # Output that is not a frame (an interpreter's error message read as a header, say).
            raise ContainerError(
                f"in-container listener sent something other than READY: {exc}",
                kind=AgentRunFailureKind.PROXY_START_FAILED,
            ) from exc
        except TimeoutError as exc:
            raise ContainerError(
                "in-container listener did not become ready in time",
                kind=AgentRunFailureKind.PROXY_START_FAILED,
            ) from exc
        except (anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError) as exc:
            # The process is gone before it could listen: no `python` in the image, a port
            # already in use, a container that has exited.
            raise ContainerError(
                f"in-container listener ended before it was ready ({type(exc).__name__})",
                kind=AgentRunFailureKind.PROXY_START_FAILED,
                exec_client_exit_code=await exec_client_exit_code(stream, _EXIT_CODE_WAIT_S),
            ) from exc
        if first.kind != framing.READY:
            raise ContainerError(
                f"in-container listener sent frame kind {first.kind} before READY",
                kind=AgentRunFailureKind.PROXY_START_FAILED,
            )

    only: BaseException | None = None
    try:
        try:
            async with anyio.create_task_group() as task_group:
                await read_ready()
                task_group.start_soon(demux)
                try:
                    yield inner_port
                finally:
                    shutting_down = True
                    task_group.cancel_scope.cancel()
                    # Close the channel before waiting for the tasks: a write blocked on a peer
                    # that stopped reading, and the demux's own read, end right here.
                    with anyio.CancelScope(shield=True):
                        await stream.aclose()
        except BaseExceptionGroup as group:
            only = only_exception(group)
            if only is None:
                raise
        if only is not None:  # raised outside the handler, so the group isn't its context
            raise only
    finally:
        # Every exit, the failure paths included (a bad first frame, a protocol error raised
        # out of the task group), leaves no exec channel behind.
        with anyio.CancelScope(shield=True):
            await stream.aclose()
