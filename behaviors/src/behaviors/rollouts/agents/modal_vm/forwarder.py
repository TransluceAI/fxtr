"""The Docker socket of a Modal VM sandbox, served on a local Unix socket over exec streams.

A Modal sandbox has no SSH unless the image runs one and a tunnel port is open, and a sandbox
with its network blocked can have no tunnel port at all. Exec works in every network mode, so the
driver reaches `dockerd` through it: `exec_docker_connection` runs this module as the forwarder
process of a `SocketTunnel` (`containers/socket_tunnel.py`), in the place `ssh -L` has for an SSH
host. The forwarder listens on the local socket and gives each connection its own exec of a small
relay in the guest, which connects to the daemon's socket and copies bytes both ways.

One exec per connection keeps the two ends' half-closes apart: `docker exec -i` ends its stdin
by shutting down its write side while output keeps arriving, and the relay passes that on as a
`SHUT_WR` on the daemon's socket.

The forwarder exits when the sandbox has stopped, which the tunnel reports as a lost generation.
Run as `python -m behaviors.rollouts.agents.modal_vm.forwarder SOCKET SANDBOX_ID [REMOTE_SOCKET]`.
It authenticates as the driver does (`MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`, or the Modal
configuration file), and reads `MODAL_ENVIRONMENT` likewise.
"""

import contextlib
import os
import socket
import sys
import threading
import time
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from behaviors.rollouts.agents.containers.compose_cli import DockerConnection
from behaviors.rollouts.agents.containers.remote import forwarded_socket_connection
from behaviors.rollouts.agents.containers.socket_tunnel import ReconnectPolicy
from behaviors.rollouts.agents.modal_vm.image import DOCKER_SOCKET

if TYPE_CHECKING:
    import modal

# Runs in the guest, on its own python3: stdin to the socket, the socket to stdout. Stdin's end
# becomes a half-close, so the daemon can still finish its reply; the socket's end ends the relay.
RELAY_SOURCE = """\
import os, socket, sys, threading
sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
try:
    sock.connect(sys.argv[1])
except OSError as exc:
    sys.stderr.write("connect failed: %s\\n" % exc)
    raise SystemExit(1)
def upstream():
    while True:
        data = os.read(0, 65536)
        if not data:
            break
        try:
            sock.sendall(data)
        except OSError:
            return
    try:
        sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass
threading.Thread(target=upstream, daemon=True).start()
while True:
    try:
        data = sock.recv(65536)
    except OSError:
        break
    if not data:
        break
    os.write(1, data)
"""

_POLL_INTERVAL_S = 5.0
# An exec stream can deliver nothing for about a minute and then catch up, so nothing here reads
# silence as loss; only the sandbox's own state ends the forwarder.
_EXIT_SANDBOX_STOPPED = 3


def forwarder_command(
    local_socket: Path, sandbox_id: str, remote_socket: str = DOCKER_SOCKET
) -> Sequence[str]:
    """The argv that serves `remote_socket` of the sandbox at `local_socket` until it is killed."""
    return [sys.executable, "-m", __name__, str(local_socket), sandbox_id, remote_socket]


@contextlib.asynccontextmanager
async def exec_docker_connection(
    sandbox_id: str,
    *,
    remote_socket: str = DOCKER_SOCKET,
    policy: ReconnectPolicy = ReconnectPolicy(),
) -> AsyncIterator[DockerConnection]:
    """A connection to the Docker daemon in a Modal sandbox, over exec streams.

    Works whatever the sandbox's network policy is, a fully blocked network included. The
    connection reconnects as an SSH one does; once the sandbox has stopped it is lost for good.
    """
    async with forwarded_socket_connection(
        lambda local_socket: forwarder_command(local_socket, sandbox_id, remote_socket),
        target=f"modal sandbox {sandbox_id}:{remote_socket}",
        policy=policy,
    ) as connection:
        yield connection


def _relay(sandbox: "modal.Sandbox", client: socket.socket, remote_socket: str) -> None:
    """Carry one local connection over one exec of the relay, until both directions end."""
    process: Any = None
    try:
        process = sandbox.exec("python3", "-I", "-c", RELAY_SOURCE, remote_socket, text=False)

        def downstream() -> None:
            try:
                for chunk in process.stdout:
                    client.sendall(chunk)
            except Exception:  # the local client went away, or the exec stream broke
                pass
            finally:
                with contextlib.suppress(OSError):
                    client.shutdown(socket.SHUT_WR)

        reader = threading.Thread(target=downstream, daemon=True)
        reader.start()
        try:
            while data := client.recv(65536):
                process.stdin.write(data)
                process.stdin.drain()
            process.stdin.write_eof()
            process.stdin.drain()
        except Exception:  # either end went away; the reader ends with the exec
            pass
        reader.join()
    except Exception as exc:
        sys.stderr.write(f"relay failed: {type(exc).__name__}: {exc}\n")
    finally:
        with contextlib.suppress(OSError):
            client.close()


def _watch(sandbox: "modal.Sandbox") -> None:
    """End the forwarder once the sandbox has stopped."""
    while True:
        time.sleep(_POLL_INTERVAL_S)
        try:
            exit_code = sandbox.poll()
        except Exception as exc:  # a failed poll says nothing about the sandbox
            sys.stderr.write(f"poll failed: {type(exc).__name__}: {exc}\n")
            continue
        if exit_code is not None:
            sys.stderr.write(f"the sandbox has stopped (exit code {exit_code})\n")
            sys.stderr.flush()
            os._exit(_EXIT_SANDBOX_STOPPED)


def main(argv: Sequence[str]) -> int:
    if not 3 <= len(argv) <= 4:
        sys.stderr.write("usage: forwarder SOCKET SANDBOX_ID [REMOTE_SOCKET]\n")
        return 2
    import modal

    local_socket, sandbox_id = argv[1], argv[2]
    remote_socket = argv[3] if len(argv) == 4 else DOCKER_SOCKET
    sandbox = modal.Sandbox.from_id(sandbox_id)
    exit_code = sandbox.poll()
    if exit_code is not None:
        sys.stderr.write(f"the sandbox has stopped (exit code {exit_code})\n")
        return _EXIT_SANDBOX_STOPPED
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(local_socket)
    os.chmod(local_socket, 0o600)
    server.listen(128)
    threading.Thread(target=_watch, args=(sandbox,), daemon=True).start()
    while True:
        client, _ = server.accept()
        threading.Thread(target=_relay, args=(sandbox, client, remote_socket), daemon=True).start()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
