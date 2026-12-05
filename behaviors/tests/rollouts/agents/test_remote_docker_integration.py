"""Connections to a daemon through a forwarded socket, against real Docker (opt in:
`pytest -m docker_integration`).

The far end is the local daemon behind a stand-in forwarder (`socket_forwarder.py`) that is killed
to lose the tunnel the way a dropped SSH connection loses it. With `BEHAVIORS_TEST_DOCKER` set
(see `daemon_target.py`), the SSH tunnel itself is exercised too, and so is the separation between
the process's own daemon and the one under test.
"""

import contextlib
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import pytest

from behaviors.rollouts.agents.containers import (
    DockerConnection,
    DockerConnectionLost,
    DockerProvider,
    ReconnectPolicy,
    ssh_docker_connection,
)
from behaviors.rollouts.agents.containers.docker import DockerContainer
from behaviors.rollouts.agents.containers.remote import forwarded_socket_connection
from behaviors.rollouts.agents.containers.socket_tunnel import TunnelGeneration

from .conftest import pin_image
from .daemon_target import daemon_under_test
from .env_specs import compose_spec

pytestmark = [pytest.mark.anyio, pytest.mark.docker_integration]

_FORWARDER = Path(__file__).with_name("socket_forwarder.py")


def _local_daemon_socket() -> str:
    host = subprocess.run(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if not host.startswith("unix://"):
        pytest.skip(f"the local daemon is not on a Unix socket ({host})")
    return host.removeprefix("unix://")


@contextlib.asynccontextmanager
async def _forwarded() -> AsyncIterator[DockerConnection]:
    daemon_socket = _local_daemon_socket()

    def command(local_socket: Path) -> list[str]:
        script = 'echo $$ > "$1.pid"; exec "$2" "$3" "$1" "$4"'
        return ["sh", "-c", script, "sh", str(local_socket), sys.executable, str(_FORWARDER)] + [
            daemon_socket
        ]

    async with forwarded_socket_connection(
        command,
        target="the local daemon, forwarded",
        policy=ReconnectPolicy(initial_backoff_s=0.1),
    ) as connection:
        yield connection


async def _drop(connection: DockerConnection) -> TunnelGeneration:
    """Kill the current generation's forwarder and wait until the connection has noticed."""
    assert connection.tunnel is not None
    generation = connection.tunnel.current
    assert generation is not None
    os.kill(int(Path(f"{generation.socket_path}.pid").read_text()), signal.SIGKILL)
    assert await generation.wait_lost(5.0)
    return generation


async def _sleeping_container(connection: DockerConnection) -> str:
    alpine = pin_image("alpine:3.20")
    return (
        await connection.check(["run", "-d", "--rm", "--network", "none", alpine, "sleep", "300"])
    ).strip()


async def test_a_command_on_a_lost_generation_fails_with_the_loss_and_the_next_reconnects() -> None:
    async with _forwarded() as connection:
        container_id = await _sleeping_container(connection)
        try:
            failure: list[BaseException] = []

            async def wait() -> None:
                try:
                    await connection.run(["wait", container_id])
                except DockerConnectionLost as exc:
                    failure.append(exc)

            lost: TunnelGeneration | None = None
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(wait)
                await anyio.sleep(1.0)
                lost = await _drop(connection)
            assert lost is not None
            assert failure and isinstance(failure[0], DockerConnectionLost)
            assert failure[0].generation == lost.number

            state = await connection.check(
                ["inspect", "--format", "{{.State.Running}}", container_id]
            )
            assert state.strip() == "true", "the container outlives the tunnel"
            assert connection.tunnel is not None and connection.tunnel.current is not None
            assert connection.tunnel.current.number > lost.number
        finally:
            await connection.run(["rm", "--force", container_id])


async def test_a_stream_on_a_lost_generation_fails_with_the_loss() -> None:
    async with _forwarded() as connection:
        container_id = await _sleeping_container(connection)
        try:
            container = DockerContainer(container_id, "sleeper", connection)
            stream = await container.open_stream(["cat"])
            await stream.send(b"ping\n")
            assert await stream.receive() == b"ping\n"
            await _drop(connection)
            with pytest.raises(DockerConnectionLost):
                await stream.receive()
            await stream.aclose()
        finally:
            await connection.run(["rm", "--force", container_id])


async def test_an_environment_whose_tunnel_drops_is_still_torn_down() -> None:
    alpine = pin_image("alpine:3.20")
    spec = compose_spec(
        f"services:\n  agent:\n    image: {alpine}\n    command: [sleep, '300']\n"
        "    network_mode: none\n"
    )
    async with _forwarded() as connection:
        environment = await DockerProvider(connection=connection).start(spec)
        try:
            failure: list[BaseException] = []

            async def watch() -> None:
                try:
                    await environment.watch("agent")
                except DockerConnectionLost as exc:
                    failure.append(exc)

            async with anyio.create_task_group() as task_group:
                task_group.start_soon(watch)
                await anyio.sleep(1.0)
                await _drop(connection)
            assert failure, "a lost tunnel is not reported as the service exiting"
        finally:
            await environment.stop()
        listed = await connection.check(
            ["ps", "-aq", "--filter", f"label=com.docker.compose.project={environment.project}"]
        )
        assert listed.strip() == ""


async def test_an_ssh_tunnel_reconnects_after_its_ssh_process_dies() -> None:
    target = daemon_under_test().ssh
    if target is None:
        pytest.skip("the daemon under test is not reached over SSH (BEHAVIORS_TEST_DOCKER)")
    async with ssh_docker_connection(
        target, policy=ReconnectPolicy(initial_backoff_s=0.1)
    ) as connection:
        assert connection.tunnel is not None and connection.tunnel.current is not None
        first = connection.tunnel.current
        assert first.pid is not None
        os.kill(first.pid, signal.SIGKILL)
        assert await first.wait_lost(5.0)
        version = await connection.check(["version", "--format", "{{.Server.Version}}"])
        assert version.strip()
        assert connection.tunnel.current is not None
        assert connection.tunnel.current.number > first.number


async def test_cleanup_checks_inspect_the_daemon_under_test() -> None:
    daemon = daemon_under_test()
    if not daemon.is_remote:
        pytest.skip("needs a daemon other than the process's own (BEHAVIORS_TEST_DOCKER)")
    alpine = pin_image("alpine:3.20")
    spec = compose_spec(
        f"services:\n  agent:\n    image: {alpine}\n    command: [sleep, '300']\n"
        "    network_mode: none\n"
    )
    environment = await DockerProvider(connection=daemon.connection()).start(spec)
    label = f"label=com.docker.compose.project={environment.project}"
    try:
        assert daemon.docker("ps", "-q", "--filter", label).stdout.strip()
        process_default = subprocess.run(
            ["docker", "ps", "-q", "--filter", label], capture_output=True, text=True, check=True
        )
        assert process_default.stdout.strip() == "", "the project lives only on the test daemon"
    finally:
        await environment.stop()
    assert daemon.docker("ps", "-aq", "--filter", label).stdout.strip() == ""
