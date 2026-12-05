"""Test doubles for the stdio tunnels.

`LocalProcessContainer` runs commands (the tunnels' injected scripts among them) as host
subprocesses, so a tunnel can be exercised over real sockets without Docker.
"""

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import anyio
import anyio.abc

from behaviors.rollouts.agents.containers import ExecResult, ExecStream


class _ProcessStream(ExecStream):
    """A bidirectional byte stream over a local subprocess's stdin/stdout; the subprocess is its
    own exec client."""

    def __init__(self, process: anyio.abc.Process, stderr_path: Path) -> None:
        self._process = process
        self.stderr_path = stderr_path

    async def receive(self, max_bytes: int = 65536) -> bytes:
        assert self._process.stdout is not None
        return await self._process.stdout.receive(max_bytes)

    async def send(self, item: bytes) -> None:
        assert self._process.stdin is not None
        await self._process.stdin.send(item)

    async def send_eof(self) -> None:
        assert self._process.stdin is not None
        await self._process.stdin.aclose()

    async def client_exit_code(self, timeout_s: float) -> int | None:
        with anyio.move_on_after(timeout_s):
            await self._process.wait()
        code = self._process.returncode
        return code if code is not None and code >= 0 else None

    async def aclose(self) -> None:
        if self._process.returncode is None:
            try:
                self._process.kill()
            except ProcessLookupError:
                pass
        with anyio.CancelScope(shield=True):
            await self._process.aclose()


@dataclass
class LocalProcessContainer:
    """A minimal `Container` that runs commands as host subprocesses (no Docker).

    Implements just enough of the protocol to drive `run_in_container_listener`. Because everything
    runs on the host, the injected listener script binds the host's own loopback and a host-side
    test client can reach it directly. `cwd` is the directory commands run in, as a container's
    working directory would be.
    """

    def __init__(self, cwd: Path | None = None) -> None:
        self.cwd = cwd

    async def exec(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout_s: float | None = None,
    ) -> ExecResult:
        result = await anyio.run_process(command, check=False, cwd=cwd or self.cwd)
        return ExecResult(
            stdout=result.stdout.decode("utf-8", "replace"),
            stderr=result.stderr.decode("utf-8", "replace"),
            exit_code=result.returncode,
        )

    async def open_stream(
        self, command: list[str], *, env: dict[str, str] | None = None
    ) -> anyio.abc.ByteStream:
        stderr_file = tempfile.NamedTemporaryFile(
            prefix="local-process-", suffix=".stderr", delete=False
        )
        try:
            process = await anyio.open_process(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                cwd=self.cwd,
            )
        finally:
            stderr_file.close()
        return _ProcessStream(process, Path(stderr_file.name))

    async def upload(self, local: Path, remote: str) -> None:
        target = anyio.Path(remote)
        await target.parent.mkdir(parents=True, exist_ok=True)
        await target.write_bytes(await anyio.Path(local).read_bytes())

    async def download(self, remote: str, local: Path) -> None:
        await anyio.Path(local).write_bytes(await anyio.Path(remote).read_bytes())

    async def stop(self) -> None:
        return None
