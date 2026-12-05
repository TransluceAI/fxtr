"""What the builder enforces on real Docker (opt in with `pytest -m docker_integration`).

The Dockerfile lint no longer reads Dockerfiles; BuildKit's source policy and the pinned frontend
do the refusing at build time. These tests are the behavioral contract for that: pinned bases
build, unpinned bases and remote `ADD` sources are refused by name (also when inherited through
`ONBUILD`), an author's `# syntax=` directive is ignored, and an `x-layer` is applied as root on
top of the service's image with its user restored.
"""

import pytest

from behaviors.rollouts.agents.containers import (
    DockerConnection,
    DockerfileFragment,
    EnvironmentSpec,
    EnvironmentSpecError,
    running_environment,
    single_service_environment,
)
from behaviors.rollouts.agents.containers import docker as docker_module

from .conftest import docker_provider, pin_image
from .daemon_target import daemon_under_test

pytestmark = [pytest.mark.anyio, pytest.mark.docker_integration]

_BASE_TAG = "python:3.12-alpine"


@pytest.fixture(scope="session")
def base() -> str:
    return pin_image(_BASE_TAG)


async def _build_fails(dockerfile: str, match: str) -> None:
    spec = single_service_environment(dockerfile, egress=None)
    with pytest.raises(EnvironmentSpecError, match=match):
        await docker_provider().build(spec)


async def test_unpinned_from_is_refused_by_name() -> None:
    await _build_fails(
        "FROM alpine:3.21\n", "denied the source 'docker-image://docker.io/library/alpine:3.21'"
    )


async def test_remote_add_sources_are_refused(base: str) -> None:
    await _build_fails(
        f"FROM {base}\nADD https://example.com/ /x\n", "denied the source 'https://example.com/'"
    )
    await _build_fails(
        f"FROM {base}\nADD https://github.com/moby/buildkit.git /src\n",
        "denied the source 'git://github.com/moby/buildkit.git'",
    )


async def test_inherited_onbuild_trigger_is_refused_when_it_fires(base: str) -> None:
    await _build_fails(
        f"FROM {base} AS parent\nONBUILD ADD https://example.com/ /x\nFROM parent\n",
        "denied the source 'https://example.com/'",
    )


async def test_an_authors_syntax_directive_does_not_pick_the_frontend(base: str) -> None:
    # Without the pinned BUILDKIT_SYNTAX argument this would try to fetch example.invalid.
    spec = single_service_environment(
        f"# syntax=example.invalid/frontend:1\nFROM {base}\nRUN true\n", egress=None
    )
    await docker_provider().build(spec)


async def test_layer_is_applied_as_root_and_the_user_is_restored(base: str) -> None:
    spec = single_service_environment(
        f"FROM {base}\nRUN echo task > /task\nUSER 1000:1000\n",
        egress=None,
        layer=DockerfileFragment(content="RUN echo harness > /h\n"),
    )
    async with running_environment(docker_provider(), spec) as environment:
        (agent,) = environment.services.values()
        result = await agent.exec(["sh", "-c", "cat /task /h; id -u"])
        assert result.stdout.split() == ["task", "harness", "1000"], result
        image = environment.image_ids["agent"]
    listing = (
        await daemon_under_test()
        .connection()
        .check(["image", "inspect", "--format", "{{.Id}}", image])
    )
    assert listing.strip() == image, "the service ran the layered image"


async def test_layer_on_a_pinned_image_needs_no_build_of_the_base(base: str) -> None:
    spec = EnvironmentSpec(
        {
            "compose.yaml": (
                f"services:\n  a:\n    image: {base}\n    command: ['sleep', 'infinity']\n"
                "    network_mode: none\n    x-layer: ./layer\n"
            ).encode(),
            "layer/Dockerfile": b"COPY note.txt /note\n",
            "layer/note.txt": b"layered\n",
        }
    )
    async with running_environment(docker_provider(), spec) as environment:
        assert (await environment.services["a"].exec(["cat", "/note"])).stdout == "layered\n"


async def test_layer_refuses_a_base_that_carries_onbuild_triggers(base: str) -> None:
    spec = single_service_environment(
        f"FROM {base}\nONBUILD RUN true\n",
        egress=None,
        layer=DockerfileFragment(content="RUN true\n"),
    )
    with pytest.raises(EnvironmentSpecError, match="ONBUILD trigger"):
        await docker_provider().build(spec)


async def test_a_cached_layered_image_runs_without_its_base(base: str) -> None:
    # A base only a layer was built from is a build input, not a runtime requirement: once the
    # layered image exists, starting the environment must not need (or fetch) the base again.
    alpine = pin_image("alpine:3.21")
    spec = EnvironmentSpec(
        {
            "compose.yaml": (
                f"services:\n  a:\n    image: {alpine}\n    command: ['sleep', 'infinity']\n"
                "    network_mode: none\n    x-layer: ./layer\n"
            ).encode(),
            "layer/Dockerfile": b"RUN echo layered > /l\n",
        }
    )
    provider = docker_provider()
    await provider.build(spec)
    connection = daemon_under_test().connection()
    await connection.check(["image", "rm", alpine])
    async with running_environment(provider, spec) as environment:
        assert (await environment.services["a"].exec(["cat", "/l"])).stdout == "layered\n"
    exit_code, _, _ = await connection.run(["image", "inspect", alpine])
    assert exit_code != 0, "the base was not pulled back to start a cached layered image"


async def test_the_first_build_runs_the_policy_canary() -> None:
    docker_host = daemon_under_test().docker_host
    # Fresh: the canary has not run on it yet.
    connection = DockerConnection.for_host(docker_host) if docker_host else DockerConnection()
    await docker_module._ensure_policy_enforced(connection)  # pyright: ignore[reportPrivateUsage]
    assert connection.policy_enforced
    canary = await connection.check(
        ["image", "inspect", "--format", "{{.Id}}", "agent-env:policy-canary"]
    )
    assert canary.strip().startswith("sha256:")
