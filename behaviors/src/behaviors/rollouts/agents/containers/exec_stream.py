"""The stream `Container.open_stream` returns: a byte stream that can also say how its exec client
ended. A module of its own so that the provider implementations can subclass it without importing
the container interfaces (which import them in turn)."""

from abc import abstractmethod

import anyio.abc


class ExecStream(anyio.abc.ByteStream):
    """A stream from `Container.open_stream` that can also say how its exec client ended.

    When the process at the other end exits, the client exits with its exit code; when the
    channel itself is lost (the client killed, or its connection to the provider gone), the client
    ends some other way while the process may still be running.
    """

    @abstractmethod
    async def client_exit_code(self, timeout_s: float) -> int | None:
        """The exec client's exit code, waiting up to `timeout_s` for it to exit; None if it is
        still running then, or it ended without one (killed by a signal)."""
        ...


async def exec_client_exit_code(stream: anyio.abc.ByteStream, timeout_s: float) -> int | None:
    """`stream`'s exec client exit code, or None when the stream is not an `ExecStream`."""
    if isinstance(stream, ExecStream):
        return await stream.client_exit_code(timeout_s)
    return None
