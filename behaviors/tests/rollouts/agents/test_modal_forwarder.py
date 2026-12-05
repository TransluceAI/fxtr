"""The Modal exec forwarder without Modal: the guest-side relay against a local Unix socket, and
the forwarder's per-connection pump over a stand-in for a sandbox's exec."""

import os
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from behaviors.rollouts.agents.modal_vm.forwarder import (
    RELAY_SOURCE,
    _relay,  # pyright: ignore[reportPrivateUsage]
    forwarder_command,
)


@pytest.fixture
def daemon_socket() -> Iterator[str]:
    """A Unix socket server standing in for dockerd on one connection at a time: it reads until
    its client half-closes, then answers with what it read and closes."""
    # Unix socket paths are limited to about 104 bytes, and macOS's per-user temp directory is
    # long, so the socket goes under /tmp.
    directory = tempfile.mkdtemp(prefix="fwd-", dir="/tmp" if Path("/tmp").is_dir() else None)
    path = os.path.join(directory, "d.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(8)

    def serve() -> None:
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            received = b""
            while chunk := connection.recv(65536):
                received += chunk
            connection.sendall(b"after-eof:" + received)
            connection.close()

    threading.Thread(target=serve, daemon=True).start()
    yield path
    server.close()


def test_the_relay_passes_stdins_end_on_as_a_half_close(daemon_socket: str) -> None:
    """`docker exec -i` ends its stdin while output is still to come: the daemon must see the
    end of input and still be able to answer."""
    payload = os.urandom(1 << 20) + bytes(range(256))
    result = subprocess.run(
        [sys.executable, "-I", "-c", RELAY_SOURCE, daemon_socket],
        input=payload,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert result.stdout == b"after-eof:" + payload


def test_the_relay_fails_when_the_socket_is_not_there() -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-c", RELAY_SOURCE, "/nonexistent/docker.sock"],
        input=b"",
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 1 and b"connect failed" in result.stderr


class _Stdin:
    def __init__(self, process: "subprocess.Popen[bytes]") -> None:
        self._pipe = process.stdin
        assert self._pipe is not None

    def write(self, data: bytes) -> None:
        assert self._pipe is not None
        self._pipe.write(data)

    def drain(self) -> None:
        assert self._pipe is not None
        if not self._pipe.closed:
            self._pipe.flush()

    def write_eof(self) -> None:
        assert self._pipe is not None
        self._pipe.close()


class _Process:
    """A local process with the parts of Modal's exec handle the forwarder uses."""

    def __init__(self, process: "subprocess.Popen[bytes]") -> None:
        self.stdin = _Stdin(process)
        self._stdout = process.stdout

    @property
    def stdout(self) -> Iterator[bytes]:
        assert self._stdout is not None
        while chunk := self._stdout.read1(65536):  # type: ignore[attr-defined]
            yield chunk


class _Sandbox:
    """Runs what the forwarder execs here, with this interpreter standing in for the guest's."""

    def __init__(self) -> None:
        self.commands: list[tuple[str, ...]] = []

    def exec(self, *command: str, text: bool) -> _Process:
        assert not text
        self.commands.append(command)
        process = subprocess.Popen(
            [sys.executable, *command[1:]], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        return _Process(process)


def test_one_local_connection_is_carried_over_one_exec_of_the_relay(daemon_socket: str) -> None:
    sandbox = _Sandbox()
    ours, theirs = socket.socketpair()
    pump = threading.Thread(target=_relay, args=(sandbox, theirs, daemon_socket), daemon=True)
    pump.start()
    payload = os.urandom(256 * 1024)
    ours.sendall(payload)
    ours.shutdown(socket.SHUT_WR)
    received = b""
    while chunk := ours.recv(65536):
        received += chunk
    pump.join(30)
    assert not pump.is_alive()
    assert received == b"after-eof:" + payload
    (command,) = sandbox.commands
    assert command == ("python3", "-I", "-c", RELAY_SOURCE, daemon_socket)


def test_an_exec_that_cannot_start_closes_the_local_connection() -> None:
    class _Broken:
        def exec(self, *command: str, text: bool) -> Any:
            raise RuntimeError("the sandbox is gone")

    ours, theirs = socket.socketpair()
    _relay(_Broken(), theirs, "/var/run/docker.sock")  # pyright: ignore[reportArgumentType]
    assert ours.recv(1) == b"", "the client sees the connection end"


def test_the_forwarder_is_this_module_run_with_the_drivers_interpreter() -> None:
    command = forwarder_command(Path("/tmp/x/g1.sock"), "sb-123")
    assert command == [
        sys.executable,
        "-m",
        "behaviors.rollouts.agents.modal_vm.forwarder",
        "/tmp/x/g1.sock",
        "sb-123",
        "/var/run/docker.sock",
    ]
