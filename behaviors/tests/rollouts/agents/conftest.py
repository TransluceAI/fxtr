"""Shared fixtures for the behaviors.rollouts.agents test suite.

For the Docker integration suites: `pin_image` pulls an image on the daemon under test
(`daemon_target.py`) and returns a digest-pinned reference, and `docker_provider()` is a
`DockerProvider` on that daemon whose policy grants the coding allow-set. `node_image` is a
digest-pinned Node base (for CLIs installed
with npm) with the tooling such CLIs expect (procps, git, CA certificates, and python3 for the
in-container scripts); `NodeBase.environment(layer)` is a one-service spec on it with `layer`
applied by the provider.
"""

from collections.abc import Iterator
from dataclasses import dataclass

import pytest

# By the name this package is imported under, which depends on where the nearest directory
# without an `__init__.py` is; a name that doesn't match is ignored without a word.
pytest.register_assert_rewrite(f"{__package__}.provider_contract")
from behaviors.rollouts.agents.containers import (  # noqa: E402 - after the assert rewrite
    DEFAULT_CODING_ALLOWED_HOSTS,
    DockerfileFragment,
    DockerProvider,
    EgressPolicy,
    EnvironmentSpec,
    ProviderPolicy,
    single_service_environment,
)

# Relative, like the test modules' imports, so this file and the tests share one copy of the
# module holding the record of the selected daemon.
from .daemon_target import daemon_under_test, selected_test_daemon  # noqa: E402

_BASE_TAG = "node:22-bookworm-slim"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="session", autouse=True)
def _daemon_under_test() -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    """Start the daemon `BEHAVIORS_TEST_DOCKER` selects for the session (see daemon_target.py)."""
    with selected_test_daemon():
        yield


def pin_image(tag: str) -> str:
    """Pull an image on the daemon under test and return a digest-pinned reference (specs
    require one)."""
    daemon = daemon_under_test()
    daemon.docker("pull", tag)
    return daemon.docker(
        "image", "inspect", "--format", "{{index .RepoDigests 0}}", tag
    ).stdout.strip()


def docker_provider(**overrides: object) -> DockerProvider:
    """A Docker provider on the daemon under test whose policy grants the coding allow-set and
    unrestricted egress, so a spec in the suite gets whatever egress it asks for."""
    policy = ProviderPolicy(egress_ceiling=frozenset(DEFAULT_CODING_ALLOWED_HOSTS), allow_full=True)
    overrides.setdefault("policy", policy)
    overrides.setdefault("connection", daemon_under_test().connection())
    return DockerProvider(**overrides)  # type: ignore[arg-type]


@dataclass(frozen=True)
class NodeBase:
    """The pinned Node base Dockerfile that integration environments extend."""

    dockerfile: str

    def environment(
        self,
        layer: DockerfileFragment | None = None,
        *,
        service: str = "agent",
        egress: EgressPolicy | None = None,
    ) -> EnvironmentSpec:
        """A one-service spec on the base, with `layer` applied on top by the provider, and no
        route out unless `egress` grants one."""
        return single_service_environment(
            self.dockerfile, service=service, layer=layer, egress=egress
        )


@pytest.fixture(scope="session")
def node_image() -> NodeBase:
    """A digest-pinned Node base with the tooling coding CLIs expect."""
    base = pin_image(_BASE_TAG)
    return NodeBase(
        dockerfile=(
            f"FROM {base}\n"
            # python3 is for the in-container stdlib scripts (the proxy listener, the port
            # tunnel's dialer).
            "RUN apt-get update && apt-get install -y --no-install-recommends "
            "procps git ca-certificates python3 && rm -rf /var/lib/apt/lists/*\n"
        )
    )
