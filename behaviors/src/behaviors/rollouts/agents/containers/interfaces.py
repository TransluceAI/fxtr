"""Container provider interfaces.

Exec-based, with long-lived bidirectional byte streams for the stdio interaction channels.

A provider serves an `EnvironmentSpec` (a compose file tree) as a running `Environment`: the
author's services by name, each a `Container`. It must either enforce everything the spec asks
for or raise `UnsupportedCapabilityError`; one that silently ignored a requirement would let a run
believe it was (say) network-isolated when it wasn't, quietly invalidating the results.
"""

from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

import anyio
import anyio.abc

from behaviors.rollouts.agents.containers.errors import (
    ContainerError,
    EnvironmentExpired,
    EnvironmentSpecError,
    ExecTimeoutError,
    ServiceStartError,
    UnsupportedCapabilityError,
)
from behaviors.rollouts.agents.containers.exec_stream import ExecStream
from behaviors.rollouts.agents.containers.prepared import PreparedEnvironment
from behaviors.rollouts.agents.containers.spec import EnvironmentSpec

__all__ = [
    "Container",
    "ExecStream",
    "ContainerError",
    "ContainerProvider",
    "Environment",
    "EnvironmentExpired",
    "EnvironmentSpecError",
    "ExecResult",
    "ExecTimeoutError",
    "HostGatewayProxyPlacement",
    "InContainerProxyPlacement",
    "ProxyPlacement",
    "ServiceExit",
    "ServiceStartError",
    "UnsupportedCapabilityError",
    "running_environment",
]


@dataclass(frozen=True)
class ExecResult:
    """Outcome of a run-to-completion command inside a container."""

    stdout: str
    stderr: str
    exit_code: int


@dataclass(frozen=True)
class HostGatewayProxyPlacement:
    """The container can dial a host-listening server directly (local Docker's host gateway).

    Attributes:
        host_from_container: Hostname at which the *container* reaches the host (e.g.
            `host.docker.internal`).
        bind_host: Host interface the server should bind.
        open_port: Called with the container and the server's bound port before the endpoint is
            handed to the harness. A provider whose containers reach the host through an egress
            relay uses it to let that one port bypass the relay, so the container's connection
            reaches the server directly (and a dropped connection is seen as such).
    """

    host_from_container: str
    bind_host: str = "0.0.0.0"
    open_port: Callable[["Container", int], Awaitable[None]] | None = None
    kind: Literal["host_gateway"] = "host_gateway"


@dataclass(frozen=True)
class InContainerProxyPlacement:
    """The container is served by an in-container listener tunneled over exec stdio.

    The listener accepts on `localhost:{inner_port}` inside the container and tunnels every
    connection to the host over the exec stdio channel, so it needs no network route out of the
    container at all. It is a stdlib-only Python script, so the image must have `python3`.
    """

    inner_port: int = 8971
    kind: Literal["in_container"] = "in_container"


# How a host-side server (the run's capture proxy) is made reachable from inside one service.
ProxyPlacement = HostGatewayProxyPlacement | InContainerProxyPlacement


class Container(Protocol):
    """A running container: one service of an `Environment`."""

    async def exec(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout_s: float | None = None,
    ) -> ExecResult:
        """Run a command to completion.

        Raises `ExecTimeoutError` on timeout, after ending the command in the container as far
        as the provider can, and saying in the error what that established; a cancelled call
        gets the same best-effort cleanup. The timeout is the command's, and the container keeps
        running.
        """
        ...

    async def open_stream(
        self, command: list[str], *, env: dict[str, str] | None = None
    ) -> anyio.abc.ByteStream:
        """Long-lived bidirectional stdin/stdout stream (for stdio protocol transports).

        A provider that can tell how the stream's exec client ended returns an `ExecStream`.
        """
        ...

    async def upload(self, local: Path, remote: str) -> None:
        """Copy a local file into the container, creating parent directories as needed."""
        ...

    async def download(self, remote: str, local: Path) -> None:
        """Copy a file out of the container; raises `FileNotFoundError` if it doesn't exist."""
        ...

    async def stop(self) -> None:
        """Stop and remove the container. Idempotent."""
        ...


@dataclass(frozen=True)
class ServiceExit:
    """A service's main process exited.

    Attributes:
        service: The service's name.
        exit_code: The process/container exit code, or None if the provider can't report one.
        expected: True when the exit followed a stop the caller asked for (`stop_service`, or the
            environment's own teardown), False for an exit nobody requested.
        egress_sidecar: True when it was the provider's egress sidecar for the service that
            exited, not the service's own process. The service has lost its network namespace's
            owner and every route out, so the provider reports it as the service's death; the
            exit code is the sidecar's.
    """

    service: str
    exit_code: int | None
    expected: bool
    egress_sidecar: bool = False


class Environment(Protocol):
    """A running environment: the author's services, driven as one lifecycle unit.

    The environment observes its services (`watch`, `service_exit`); whether an exit matters is
    the caller's decision. Sidecars a provider adds for containment are not services here, so a
    service name can never resolve to one.
    """

    @property
    def services(self) -> Mapping[str, Container]:
        """The author's running services by name (a profiled service appears once started)."""
        ...

    @property
    def image_ids(self) -> Mapping[str, str]:
        """The image each running service was created from, by service name."""
        ...

    async def start_service(self, name: str) -> None:
        """Start a profiled service, first starting any dependency that has never run."""
        ...

    async def stop_service(self, name: str) -> None:
        """Stop a service; its `watch` then reports an expected exit."""
        ...

    async def watch(self, name: str) -> ServiceExit:
        """Block until the service's main process exits; later calls return the retained exit."""
        ...

    def service_exit(self, name: str) -> ServiceExit | None:
        """The service's retained exit, or None while it runs. Non-blocking."""
        ...

    def proxy_placement(self, name: str) -> ProxyPlacement:
        """How a host-side server is made reachable from inside the named service."""
        ...


class ContainerProvider(Protocol):
    """Serves environment specs. Implementations: local Docker, and Docker on hosts obtained
    from a compute provider (`hosts.provider.HostedDockerProvider`)."""

    async def prepare(self, spec: EnvironmentSpec) -> PreparedEnvironment:
        """Make every image the spec runs available to this provider and resolve each to an
        immutable reference. Admission runs first, so a spec the policy refuses prepares nothing."""
        ...

    def environment(
        self, prepared: PreparedEnvironment, *, may_exit: frozenset[str] = frozenset()
    ) -> AbstractAsyncContextManager[Environment]:
        """Run the prepared environment for the duration of the block, enforcing everything the
        spec asks for, and tear it down on the way out, also when the block is cancelled.

        It runs exactly the images `prepared` records and never builds or resolves again.
        `may_exit` names services whose exiting with code 0 during startup is not a failure (a
        job that finishes early). A provider may bound the environment's lifetime: when it does,
        it cancels the block shortly before the bound, tears down, and raises
        `EnvironmentExpired`.
        """
        ...


@runtime_checkable
class LifetimeBoundedProvider(Protocol):
    """A `ContainerProvider` that bounds each environment's lifetime, and says by how much."""

    @property
    def environment_lifetime_s(self) -> float:
        """How long the block of `environment()` may run, at most, before the provider cancels
        it and raises `EnvironmentExpired` (startup included)."""
        ...


@asynccontextmanager
async def running_environment(
    provider: ContainerProvider,
    source: EnvironmentSpec | PreparedEnvironment,
    *,
    may_exit: frozenset[str] = frozenset(),
) -> AsyncGenerator[Environment]:
    """`provider.environment`, preparing a spec first."""
    prepared = source if isinstance(source, PreparedEnvironment) else await provider.prepare(source)
    async with provider.environment(prepared, may_exit=may_exit) as environment:
        yield environment
