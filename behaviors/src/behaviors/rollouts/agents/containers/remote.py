"""Connections to remote Docker daemons through a forwarded Unix socket.

`forwarded_socket_connection` runs one forwarder process per tunnel generation and points the
connection's commands at the local socket it serves, so every `docker` and `docker compose` call,
including long-lived `docker exec -i` streams, travels over that forwarder without starting
anything on the remote host per call. See `socket_tunnel.py` for generations, loss and
reconnection. Two forwarders exist: `ssh -L` (`ssh_docker_connection`, here) and Modal's exec
forwarder (`modal_vm/forwarder.py`).

An SSH connection never shares an SSH connection with anything else: it disables connection
sharing (`ControlMaster`), and a lease target ignores the user's ssh configuration entirely.
Several targets can share one address and host key (microVM clones restored from one snapshot are
reached through one host, at different socket paths), so nothing here is keyed by address.
"""

import contextlib
import tempfile
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import anyio

from behaviors.rollouts.agents.containers.compose_cli import (
    DockerConnection,
    ForwardedSocket,
    base_environment,
    probe_daemon,
)
from behaviors.rollouts.agents.containers.socket_tunnel import (
    BeforeReconnect,
    IdentityCheck,
    ReconnectPolicy,
    SocketTunnel,
)


@dataclass(frozen=True)
class SshTarget:
    """Where and how to reach a remote host over SSH.

    Attributes:
        destination: `user@host` (or a host alias, when `use_user_config` is set).
        port: The SSH port, or None for the default.
        identity_file: The private key to use, exclusively; None to use the user's keys and agent.
        known_hosts_file: The only known_hosts file to trust, with strict checking; None for the
            user's.
        use_user_config: Read the user's ssh configuration (aliases, proxies, keys). Leases set
            this False so nothing from it applies.
    """

    destination: str
    port: int | None = None
    identity_file: Path | None = None
    known_hosts_file: Path | None = None
    use_user_config: bool = True

    def describe(self, remote_socket: str) -> str:
        port = f":{self.port}" if self.port is not None else ""
        return f"{self.destination}{port}:{remote_socket}"


def ssh_options(target: SshTarget) -> list[str]:
    """The options every connection to `target` uses: no shared connections, no forwarded agent
    or display, its own key and known_hosts when it has them, and the user's configuration only
    when asked for."""
    argv: list[str] = []
    if not target.use_user_config:
        argv += ["-F", "/dev/null"]
    options = [
        "ServerAliveInterval=15",
        "ServerAliveCountMax=3",
        "ConnectTimeout=15",
        "BatchMode=yes",
        "ControlMaster=no",
        "ControlPath=none",
        "ForwardAgent=no",
        "ForwardX11=no",
    ]
    if target.identity_file is not None:
        options += [f"IdentityFile={target.identity_file}", "IdentitiesOnly=yes"]
    if target.known_hosts_file is not None:
        options += [
            f"UserKnownHostsFile={target.known_hosts_file}",
            "GlobalKnownHostsFile=/dev/null",
            "StrictHostKeyChecking=yes",
        ]
    for option in options:
        argv += ["-o", option]
    if target.port is not None:
        argv += ["-p", str(target.port)]
    return argv


def ssh_command(target: SshTarget, local_socket: Path, remote_socket: str) -> list[str]:
    """The `ssh` argv that serves `remote_socket` at `local_socket` until it is killed."""
    return [
        "ssh",
        "-N",
        *ssh_options(target),
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "StreamLocalBindUnlink=yes",
        "-L",
        f"{local_socket}:{remote_socket}",
        target.destination,
    ]


@contextlib.asynccontextmanager
async def forwarded_socket_connection(
    command: Callable[[Path], Sequence[str]],
    *,
    target: str,
    identity_check: IdentityCheck | None = None,
    before_reconnect: BeforeReconnect | None = None,
    policy: ReconnectPolicy = ReconnectPolicy(),
) -> AsyncIterator[DockerConnection]:
    """A connection whose commands run through a local socket served by `command`.

    `command` is the forwarder's argv given the socket path it must serve. The connection is
    unusable after the block exits.

    The tunnel's tasks run in a task group around the block, which would deliver anything the
    block raises inside an exception group. A group holding one exception is unwrapped here, so
    that the block's own error (a `DockerConnectionLost`, say) comes out as itself and callers
    need not look inside groups; a group of several is raised as it is."""
    # Unix socket paths are limited to about 104 bytes, and macOS's per-user temp directory is
    # long, so the sockets go under /tmp.
    directory = Path(tempfile.mkdtemp(prefix="dkr-", dir="/tmp" if Path("/tmp").is_dir() else None))
    env = base_environment("explicit_only")

    async def probe(docker_host: str) -> str:
        return await probe_daemon(env, docker_host)

    only: BaseException | None = None
    try:
        async with anyio.create_task_group() as task_group:
            tunnel = SocketTunnel(
                target=target,
                command=command,
                directory=directory,
                probe=probe,
                task_group=task_group,
                identity_check=identity_check,
                before_reconnect=before_reconnect,
                policy=policy,
            )
            try:
                await tunnel.start()
                yield DockerConnection(endpoint=ForwardedSocket(tunnel))
            finally:
                await tunnel.aclose()
    except BaseExceptionGroup as group:
        only = _only_exception(group)
        if only is None:
            raise
    if only is not None:  # raised outside the handler, so the group doesn't become its context
        raise only


def _only_exception(group: BaseExceptionGroup[BaseException]) -> BaseException | None:
    """The one exception `group` holds, through nested groups of one, or None if it holds more."""
    while len(group.exceptions) == 1:
        inner = group.exceptions[0]
        if not isinstance(inner, BaseExceptionGroup):
            return inner
        group = inner
    return None


@contextlib.asynccontextmanager
async def ssh_docker_connection(
    target: SshTarget,
    *,
    remote_socket: str = "/var/run/docker.sock",
    identity_check: IdentityCheck | None = None,
    before_reconnect: BeforeReconnect | None = None,
    policy: ReconnectPolicy = ReconnectPolicy(),
) -> AsyncIterator[DockerConnection]:
    """A connection to the daemon listening at `remote_socket` on `target`, over SSH.

    Args:
        target: The SSH destination and how to authenticate.
        remote_socket: The daemon's socket path on the remote host.
        identity_check: Run on every tunnel generation before it is admitted; raises
            `TargetMismatchError` when the far end is not the expected daemon.
        before_reconnect: Run before every reconnection attempt.
        policy: The reconnection budget.
    """
    async with forwarded_socket_connection(
        lambda local_socket: ssh_command(target, local_socket, remote_socket),
        target=target.describe(remote_socket),
        identity_check=identity_check,
        before_reconnect=before_reconnect,
        policy=policy,
    ) as connection:
        yield connection
