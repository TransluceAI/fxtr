"""Integration tests that spin up real local Docker environments.

Deselected by default; opt in with `pytest -m docker_integration`. The provider-agnostic contract
checks live in `provider_contract.py`; this module wires them to
Docker and keeps the Docker-only cases: image build on a cache miss with tag reuse on a hit, a
different build `target` getting a different tag, and old-Python tunnel compatibility.
"""

import subprocess
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from behaviors.rollouts.agents.containers import (
    DockerContainer,
    EgressAllow,
    EnvironmentSpec,
    InContainerProxyPlacement,
    running_environment,
    single_service_environment,
)
from behaviors.rollouts.agents.containers.docker import image_tag

from .conftest import docker_provider, pin_image
from .daemon_target import daemon_under_test, requires_local_daemon
from .provider_contract import (
    check_download_missing_file,
    check_exec_cancellation,
    check_exec_cwd_env_user,
    check_exec_separates_streams_and_exit_code,
    check_exec_timeout,
    check_network_none_blocks_egress,
    check_open_stream_roundtrip,
    check_stop_is_idempotent,
    check_tunnel_reaches_in_container_server,
    check_upload_download_roundtrip,
    image_environment,
)

pytestmark = [pytest.mark.anyio, pytest.mark.docker_integration]

_BASE_TAG = "alpine:3.21"
_PYTHON_TAG = "python:3.12-slim"
# The dialer script must run on old interpreters too — arbitrary images pin arbitrary Pythons.
_OLD_PYTHON_TAG = "python:3.5-slim"


@pytest.fixture(scope="session")
def alpine_environment() -> EnvironmentSpec:
    return image_environment(pin_image(_BASE_TAG))


@pytest.fixture
async def container(alpine_environment: EnvironmentSpec) -> AsyncIterator[DockerContainer]:
    environment = await docker_provider().start(alpine_environment)
    try:
        (started,) = environment.services.values()
        assert isinstance(started, DockerContainer)
        yield started
    finally:
        await environment.stop()


async def test_exec_separates_streams_and_exit_code(container: DockerContainer) -> None:
    await check_exec_separates_streams_and_exit_code(container)


async def test_exec_cwd_env_user(container: DockerContainer) -> None:
    await check_exec_cwd_env_user(container)


async def test_exec_timeout(container: DockerContainer) -> None:
    await check_exec_timeout(container)


async def test_exec_cancellation(container: DockerContainer) -> None:
    await check_exec_cancellation(container)


async def test_open_stream_roundtrip(container: DockerContainer) -> None:
    await check_open_stream_roundtrip(container)


async def test_upload_download_roundtrip(container: DockerContainer, tmp_path: Path) -> None:
    await check_upload_download_roundtrip(container, tmp_path)


async def test_download_missing_file(container: DockerContainer, tmp_path: Path) -> None:
    await check_download_missing_file(container, tmp_path)


async def test_network_none_blocks_egress(alpine_environment: EnvironmentSpec) -> None:
    await check_network_none_blocks_egress(
        docker_provider(),
        alpine_environment,
        ["wget", "-q", "-T", "2", "-O", "-", "http://example.com"],
    )


async def test_network_none_gets_the_listener_placement(
    alpine_environment: EnvironmentSpec,
) -> None:
    async with running_environment(docker_provider(), alpine_environment) as environment:
        assert isinstance(environment.proxy_placement("agent"), InContainerProxyPlacement)
    requires_local_daemon("the host_gateway placement")
    async with running_environment(
        docker_provider(proxy_placement="host_gateway"), alpine_environment
    ) as environment:
        # Without an egress namespace there is no route to the host; the listener stays.
        assert isinstance(environment.proxy_placement("agent"), InContainerProxyPlacement)


async def test_stop_is_idempotent(alpine_environment: EnvironmentSpec) -> None:
    await check_stop_is_idempotent(docker_provider(), alpine_environment)


async def test_tunnel_reaches_in_container_server_without_network() -> None:
    await check_tunnel_reaches_in_container_server(
        docker_provider(), image_environment(pin_image(_PYTHON_TAG))
    )


async def test_tunnel_dialer_runs_on_old_python() -> None:
    await check_tunnel_reaches_in_container_server(
        docker_provider(), image_environment(pin_image(_OLD_PYTHON_TAG))
    )


def _image_present(tag: str) -> bool:
    return daemon_under_test().docker("image", "inspect", tag, check=False).returncode == 0


async def test_a_prepared_environment_runs_its_recorded_image_after_the_recipe_moves() -> None:
    daemon = daemon_under_test()
    base = pin_image(_BASE_TAG)
    marker = uuid.uuid4().hex
    spec = single_service_environment(
        f"FROM {base}\nRUN echo {marker} > /marker\n", egress=EgressAllow(allow=())
    )
    provider = docker_provider()
    prepared = await provider.prepare(spec)
    recorded, recipe = prepared.images["agent"], prepared.recipes["agent"]
    assert recorded.startswith("sha256:")
    daemon.docker("tag", base, recipe)  # the recipe's tag now names a different image
    try:
        async with running_environment(provider, prepared) as environment:
            (container,) = environment.services.values()
            assert (await container.exec(["cat", "/marker"])).stdout == f"{marker}\n"
            assert environment.image_ids["agent"] == recorded
    finally:
        daemon.docker("image", "rm", "--force", recipe, recorded, check=False)


async def test_build_on_miss_and_tag_reuse_on_hit() -> None:
    base = pin_image(_BASE_TAG)
    marker = subprocess.run(["uuidgen"], capture_output=True, text=True).stdout.strip().lower()
    dockerfile = (
        f"FROM {base} AS base\nRUN echo {marker} > /marker\n"
        f"FROM base AS extra\nRUN echo extra >> /marker\n"
    )
    spec = single_service_environment(dockerfile, egress=EgressAllow(allow=()))
    build = spec.compose.services["agent"].build
    assert build is not None
    daemon = daemon_under_test()
    platform = daemon.docker(
        "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"
    ).stdout.strip()
    tag = image_tag(spec, build, platform)
    assert not _image_present(tag)
    provider = docker_provider()
    await provider.build(spec)
    assert _image_present(tag)
    created = daemon.docker("image", "inspect", "--format", "{{.Id}}", tag).stdout
    await provider.build(spec)  # a hit: the same image, not a rebuild
    assert daemon.docker("image", "inspect", "--format", "{{.Id}}", tag).stdout == created

    # A different target is a different build with its own tag.
    targeted = EnvironmentSpec(
        {
            **spec.files,
            "compose.yaml": (
                b"services:\n  agent:\n    build: {context: ./agent, target: base}\n"
                b'    command: ["sleep", "infinity"]\n    x-egress: {allow: []}\n'
            ),
        }
    )
    targeted_build = targeted.compose.services["agent"].build
    assert targeted_build is not None and targeted_build.target == "base"
    assert image_tag(targeted, targeted_build, platform) != tag

    async with running_environment(provider, spec) as environment:
        (container,) = environment.services.values()
        result = await container.exec(["cat", "/marker"])
        assert result.stdout == f"{marker}\nextra\n"
        assert environment.image_ids["agent"] == created.strip()
    # An image pruned behind the provider's back is rebuilt by the next start, not fatal.
    daemon.docker("image", "rm", tag)
    async with running_environment(provider, spec) as environment:
        (container,) = environment.services.values()
        assert (await container.exec(["cat", "/marker"])).stdout == f"{marker}\nextra\n"
    daemon.docker("image", "rm", tag, check=False)
