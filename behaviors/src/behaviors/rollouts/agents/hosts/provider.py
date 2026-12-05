"""Docker on hosts a compute provider obtains: one host per environment, never reused.

`HostedDockerProvider` is a `ContainerProvider` over any `HostProvider`. `prepare` admits and
sizes the spec, checks the host it would need against the provider's limits, and hands the spec
to the image step. `environment(prepared)` is one nesting, all in the caller's task: a host from
the provider, a Docker connection to its daemon, the image step's load, and the services started
by an inner `DockerProvider` from the prepared record.

A host reaches nothing unless its environment needs it to, and then no more than that. An
environment in which no service was granted egress runs on a host with `network`. One in which
a service was runs on a host whose network is compiled from the grants (`egress.py`): the
machine itself reaches only what its services' allowlists name, enforced by the provider outside
the guest, while each service's sidecar on that host holds it to its own list. So a process that
escaped its container still reaches no more than the containers could. A provider that can't
enforce such a network refuses the environment before anything is built; `egress_network` can
name a wider network (an open one, say) for an operator who accepts that the sidecars are then
the only boundary.

The host bounds the environment's lifetime: shortly before its deadline the caller's block is
cancelled, the host terminated, and `HostExpired` (an `EnvironmentExpired`) raised. Teardown is
the host's termination, which removes every container, network and volume with it; the inner
provider removes only the driver's local workspace.

When the Docker connection is lost under a running environment, the provider is asked whether
the host stopped, and if it did `HostStopped` is raised with the reason, so that a host that hit
its lifetime, was reclaimed or was lost is not mistaken for a failure of the agent's.
"""

import contextlib
import logging
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Literal

import anyio

from behaviors.rollouts.agents.containers.docker import DockerEnvironment, DockerProvider
from behaviors.rollouts.agents.containers.errors import (
    ContainerError,
    DockerConnectionLost,
    UnsupportedCapabilityError,
)
from behaviors.rollouts.agents.containers.policy import AdmittedService, admit
from behaviors.rollouts.agents.containers.prepared import PreparedEnvironment
from behaviors.rollouts.agents.containers.spec import EnvironmentSpec
from behaviors.rollouts.agents.driver_watch import DEFAULT_DRIVER_TIMEOUT_S
from behaviors.rollouts.agents.hosts.admission import check_fits, check_request, network_problem
from behaviors.rollouts.agents.hosts.egress import egress_host_network
from behaviors.rollouts.agents.hosts.images import ImageStep
from behaviors.rollouts.agents.hosts.interfaces import (
    Host,
    HostImage,
    HostNetwork,
    HostProvider,
    HostRequest,
    HostStopped,
    NetworkGap,
)

logger = logging.getLogger(__name__)

# What the host's own processes (the Docker daemon, the kernel) keep beyond the services' memory
# limits.
DEFAULT_MEMORY_RESERVE_MB = 1024
DEFAULT_LIFETIME_S = 4 * 3600.0
_STOP_LOOKUP_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class HostedDockerProvider:
    """A `ContainerProvider` running each environment on its own host from `hosts`.

    Attributes:
        hosts: Where hosts come from.
        images: How an environment's images get onto them; its policy is this provider's.
        cpus: Each runtime host's CPUs.
        memory_mb: Its memory.
        disk_gb: Its disk.
        lifetime_s: Each environment's lifetime, from its host's start; the run is cancelled
            shortly before it ends. An operational bound, also on what a host the driver loses
            track of can cost.
        network: What a runtime host may reach when no service of its environment has egress.
        egress_network: What it may reach when one does. `"allowlists"` (the default) is only
            what the services' allowlists name between them, compiled by
            `egress.egress_host_network` (an unrestricted grant needs an open host). A
            `HostNetwork` is used as it is, whatever the grants: `HostNetwork.open()` leaves
            the host itself unrestricted, with the sidecars as the only boundary. None refuses
            such environments.
        egress_tolerate: The provider gaps accepted for a compiled allowlist
            (`HostNetwork.tolerate`): where the provider's boundary is wider than the grants,
            each such gap is named here or the spec is refused. The sidecars resolve names, so
            a provider whose resolver stays reachable under an allowlist needs that one.
        memory_reserve_mb: Memory kept for the host itself, beyond the services' limits.
        start_timeout_s: The inner provider's startup budget.
        listener_port: The in-container proxy listener's port.
        owner: Recorded on every host.
        host_name: What a host of this size is called in errors.
        driver_timeout_s: How long a runtime host outlives a driver it has stopped hearing from
            (`HostRequest.driver_timeout_s`); None leaves it to its lifetime.
    """

    hosts: HostProvider
    images: ImageStep
    cpus: float
    memory_mb: int
    disk_gb: int = 100
    lifetime_s: float = DEFAULT_LIFETIME_S
    network: HostNetwork = field(default_factory=HostNetwork.blocked)
    egress_network: HostNetwork | Literal["allowlists"] | None = "allowlists"
    egress_tolerate: frozenset[NetworkGap] = frozenset()
    memory_reserve_mb: int = DEFAULT_MEMORY_RESERVE_MB
    start_timeout_s: float = 300.0
    listener_port: int = 8971
    owner: str = "behaviors"
    host_name: str | None = None
    driver_timeout_s: float | None = DEFAULT_DRIVER_TIMEOUT_S

    @property
    def environment_lifetime_s(self) -> float:
        """The host's lifetime, less the reserve its teardown starts in."""
        return self.lifetime_s - self.hosts.limits.teardown_reserve_s

    def request(
        self, image: HostImage | None = None, *, network: HostNetwork | None = None
    ) -> HostRequest:
        """The runtime host an environment gets. `network` is what its services' egress grants
        need (`host_network`); None is an environment without egress."""
        return HostRequest(
            cpus=self.cpus,
            memory_mb=self.memory_mb,
            disk_gb=self.disk_gb,
            lifetime_s=self.lifetime_s,
            network=network if network is not None else self.network,
            image=image,
            owner=self.owner,
            driver_timeout_s=self.driver_timeout_s,
        )

    def host_network(self, admitted: Mapping[str, AdmittedService]) -> HostNetwork:
        """The network of the host an environment with these grants runs on, refusing the
        grants this provider has no network for."""
        with_egress = sorted(name for name, grant in admitted.items() if grant.egress is not None)
        if not with_egress:
            return self.network
        if self.egress_network is None:
            raise UnsupportedCapabilityError(
                f"services {with_egress} are granted egress, and this provider has no "
                "egress_network for the host they would run on"
            )
        if isinstance(self.egress_network, HostNetwork):
            if self.egress_network.kind == "blocked":
                raise UnsupportedCapabilityError(
                    f"services {with_egress} are granted egress, which a host with a blocked "
                    "network can't carry"
                )
            return self.egress_network
        compiled = egress_host_network(admitted, tolerate=self.egress_tolerate)
        if compiled is None:  # only empty allowlists: the sidecars need no route
            return self.network
        problem = network_problem(self.hosts.limits, compiled)
        if problem is not None:
            raise UnsupportedCapabilityError(
                f"services {with_egress} are granted egress, and {self.hosts.limits.provider} "
                f"can't hold their host to what they were granted: {problem}. "
                "egress_network=HostNetwork.open() runs them on a host with an open network, "
                "where each service's sidecar is the only thing between it and the internet"
            )
        return compiled

    def _admit(self, admitted: Mapping[str, AdmittedService]) -> HostNetwork:
        """Everything that can be refused before a host exists; returns the host's network."""
        check_fits(
            admitted,
            cpus=self.cpus,
            memory_mb=self.memory_mb,
            memory_reserve_mb=self.memory_reserve_mb,
            host=self.host_name or f"a {self.cpus:g}-CPU, {self.memory_mb} MiB host",
        )
        network = self.host_network(admitted)
        check_request(self.hosts.limits, self.request(network=network))
        return network

    async def prepare(self, spec: EnvironmentSpec) -> PreparedEnvironment:
        """Admission and sizing first (a spec that can't run here builds nothing), then the
        image step."""
        self._admit(admit(spec, self.images.policy))
        return await self.images.prepare(spec)

    @contextlib.asynccontextmanager
    async def environment(
        self, prepared: PreparedEnvironment, *, may_exit: frozenset[str] = frozenset()
    ) -> AsyncIterator[DockerEnvironment]:
        network = self._admit(prepared.admitted)
        limits = self.hosts.limits
        if prepared.platform != limits.platform:
            raise ContainerError(
                f"the environment was prepared for {prepared.platform}, and {limits.provider} "
                f"hosts run {limits.platform}"
            )
        image = await self.images.boot_image(prepared)
        async with self.hosts.host(self.request(image, network=network)) as host:
            try:
                async with host.docker_connection() as connection:
                    await self.images.load(connection, prepared)
                    inner = DockerProvider(
                        policy=self.images.policy,
                        listener_port=self.listener_port,
                        start_timeout_s=self.start_timeout_s,
                        connection=connection,
                        egress_relay=host.egress_relay,
                    )
                    async with inner.environment(
                        prepared, may_exit=may_exit, remote_teardown=False
                    ) as environment:
                        yield environment
            except DockerConnectionLost as lost:
                stopped = await self._stopped(host)
                if stopped is None:
                    raise
                raise stopped from lost

    async def _stopped(self, host: Host) -> HostStopped | None:
        """Why the host stopped, if it has and the provider can be asked in time."""
        with anyio.CancelScope(shield=True), anyio.move_on_after(_STOP_LOOKUP_TIMEOUT_S):
            try:
                stop = await self.hosts.stop(host.id)
            except Exception as exc:  # the connection's own loss is what gets raised
                logger.warning("could not ask why host %s stopped: %s", host.id, exc)
                return None
            return HostStopped(host.id, stop) if stop is not None else None
        return None
