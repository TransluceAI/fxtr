"""Provider-agnostic contract checks shared by the per-provider integration suites.

Each function asserts one piece of the `Container`/`ContainerProvider` contract. A provider's
integration module (`test_docker_integration.py`) wires them to real environments, so any provider
runs the same suite; provider-specific behavior stays in that module.
"""

from pathlib import Path

import anyio
import httpx2
import pytest

from behaviors.rollouts.agents.containers import (
    Container,
    ContainerProvider,
    DockerProvider,
    EnvironmentSpec,
    ExecTimeoutError,
    open_container_port_tunnel,
    running_environment,
    single_service_environment,
)


def image_environment(image: str, *, command: bool = True) -> EnvironmentSpec:
    """A one-service spec from a pinned image with no network route out."""
    return single_service_environment(
        f"FROM {image}\n", egress=None, command=("sleep", "infinity") if command else None
    )


async def check_exec_separates_streams_and_exit_code(container: Container) -> None:
    result = await container.exec(["sh", "-c", "echo out; echo err >&2; exit 3"])
    assert result.stdout == "out\n"
    assert result.stderr == "err\n"
    assert result.exit_code == 3


async def check_exec_cwd_env_user(container: Container) -> None:
    result = await container.exec(
        ["sh", "-c", "echo $FOO; pwd; id -un"], cwd="/tmp", env={"FOO": "bar"}, user="nobody"
    )
    assert result.stdout == "bar\n/tmp\nnobody\n"
    assert result.exit_code == 0


# A cmdline listing that matches the probe sleepers' argv (`sleep 3141`) but not its own: the
# pattern's bracket keeps the listing's `sh -c` and `grep` processes out of the count.
_COUNT_SLEEPERS = (
    "for f in /proc/[0-9]*/cmdline; do tr '\\000' ' ' < \"$f\" 2>/dev/null; echo; done "
    "| grep -c 'sleep 314[1]' || true"
)


# Forks a sleeper every 20ms, so some are born during the cleanup's passes.
_FORKING_COMMAND = ["sh", "-c", "while true; do sleep 3141 & sleep 0.02; done"]


async def _assert_cleaned_up(container: Container, what: str) -> None:
    left = await container.exec(["sh", "-c", _COUNT_SLEEPERS])
    assert left.stdout.strip() == "0", f"{what} still running: {left}"
    alive = await container.exec(["echo", "still serving"])
    assert alive.stdout == "still serving\n"


async def check_exec_timeout(container: Container) -> None:
    """A timed-out command is ended in the container, the children it keeps forking included,
    the error says what the cleanup found, and the container keeps serving."""
    with pytest.raises(ExecTimeoutError) as excinfo:
        await container.exec(_FORKING_COMMAND, timeout_s=0.5)
    assert "found no tagged process left" in str(excinfo.value)
    await _assert_cleaned_up(container, "timed-out command")


async def check_exec_cancellation(container: Container) -> None:
    """A timed command whose caller is cancelled before the deadline is cleaned up the same
    way, and the container keeps serving."""
    with anyio.move_on_after(0.5) as scope:
        await container.exec(_FORKING_COMMAND, timeout_s=30.0)
    assert scope.cancelled_caught
    await _assert_cleaned_up(container, "cancelled command")


async def check_open_stream_roundtrip(container: Container) -> None:
    stream = await container.open_stream(["cat"])
    try:
        await stream.send(b"hello stream\n")
        received = b""
        while not received.endswith(b"\n"):
            received += await stream.receive()
        assert received == b"hello stream\n"
        await stream.send_eof()
        with pytest.raises(anyio.EndOfStream):
            while True:
                await stream.receive()
    finally:
        await stream.aclose()


async def check_upload_download_roundtrip(container: Container, tmp_path: Path) -> None:
    source = tmp_path / "in.bin"
    source.write_bytes(b"\x00\x01payload")
    await container.upload(source, "/opt/deep/nested/file.bin")
    dest = tmp_path / "out.bin"
    await container.download("/opt/deep/nested/file.bin", dest)
    assert dest.read_bytes() == b"\x00\x01payload"


async def check_download_missing_file(container: Container, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        await container.download("/does/not/exist", tmp_path / "out")


async def check_network_none_blocks_egress(
    provider: ContainerProvider, spec: EnvironmentSpec, probe_command: list[str]
) -> None:
    """`probe_command` must exit nonzero when run with no network (each image has its own probe)."""
    async with running_environment(provider, spec) as environment:
        (container,) = environment.services.values()
        result = await container.exec(probe_command, timeout_s=60.0)
        assert result.exit_code != 0


async def check_stop_is_idempotent(provider: DockerProvider, spec: EnvironmentSpec) -> None:
    environment = await provider.start(spec)
    await environment.stop()
    await environment.stop()


async def check_tunnel_reaches_in_container_server(
    provider: ContainerProvider, spec: EnvironmentSpec
) -> None:
    """Serve HTTP inside a container with no network route out, fetched via the port tunnel.

    No network is deliberate: the tunnel must work with no container networking at all, since it
    rides exclusively on exec stdio. The in-container server binds all interfaces, not loopback —
    a server started via `docker exec` serving the container loopback to *another* exec process is
    broken on Docker Desktop for Mac (same quirk as the proxy's in-container listener). Binding
    all interfaces exposes nothing: the port is never published.
    """
    async with running_environment(provider, spec) as environment:
        (container,) = environment.services.values()
        await container.exec(
            ["sh", "-c", "mkdir -p /srv && echo tunneled-content > /srv/index.html"]
        )
        # `cd` wrapper instead of http.server's `--directory` (added in 3.7; the old-Python
        # case must work too).
        server = await container.open_stream(
            ["sh", "-c", "cd /srv && exec python3 -m http.server 8123"]
        )
        try:
            async with open_container_port_tunnel(container, 8123) as host_port:
                async with httpx2.AsyncClient() as client:
                    with anyio.fail_after(60):
                        while (
                            True
                        ):  # each retry spawns a fresh dialer; the server may still be starting
                            try:
                                response = await client.get(f"http://127.0.0.1:{host_port}/")
                                break
                            except httpx2.TransportError:
                                await anyio.sleep(0.3)
                assert response.status_code == 200
                assert "tunneled-content" in response.text
        finally:
            await server.aclose()
