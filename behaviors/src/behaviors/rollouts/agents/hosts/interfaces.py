"""Docker hosts: the one interface every compute provider is used through.

A *host* is a virtual machine a provider obtains for one environment, with root, a normal Linux
kernel and a Docker daemon started at boot. A `HostProvider` answers four questions about its
machines: how to get one (`host`), how the driver reaches its daemon (`Host.docker_connection`),
how an environment's images get there (`Host.snapshot`, or a registry the image step pulls from;
see `images.py`), and its lifetime and limits (`HostLimits`).

Everything a caller can ask for is said in this module's vocabulary, never a provider's: a
`HostRequest` names CPUs, memory, disk, a lifetime and a `HostNetwork`, and the provider turns
that into its own terms (on Modal, a `(request, limit)` pair and its outbound allowlists). What
a provider cannot do is declared in its `HostLimits` and refused by `admission.check_request`
before any machine exists. A provider must enforce what a request asks for or refuse it; one that
quietly did less would let a run believe it was cut off from the network when it wasn't.

A host's network is the outer of two boundaries. Inside the host, each service with egress is
held to its own allowlist by its sidecar (`containers/egress.py`); the `HostNetwork` is what the
machine as a whole may reach, enforced by the provider outside the guest, so it still holds
against a process that has escaped its container. `egress.py` derives the one from the other.

Implementation: `modal_vm.hosts.ModalHosts`.
"""

import ipaddress
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

from behaviors.rollouts.agents.containers.compose_cli import DockerConnection
from behaviors.rollouts.agents.containers.egress import EgressRelay, validate_allowlist_entry
from behaviors.rollouts.agents.containers.errors import ContainerError, EnvironmentExpired
from behaviors.rollouts.agents.containers.interfaces import ExecResult
from behaviors.rollouts.agents.containers.spec import is_ip_entry
from behaviors.rollouts.agents.driver_watch import DEFAULT_DRIVER_TIMEOUT_S
from behaviors.rollouts.agents.failures import AgentRunFailureKind

NetworkKind = Literal["open", "blocked", "allowlist"]


class NetworkGap(StrEnum):
    """Something a provider leaves reachable under a network policy that should exclude it.

    A provider declares the gaps of each policy it offers (`HostLimits.networks`), and a request
    gets that policy only by naming every one of them in `HostNetwork.tolerate`.
    """

    PROVIDER_DNS = "provider_dns"
    """The provider's own resolver answers, for any name. Data can leave in the names asked."""
    PROVIDER_REGISTRY = "provider_registry"
    """The provider's image registry and the storage behind it are reachable."""
    DOMAIN_FRONTING = "domain_fronting"
    """A name is matched when a connection is opened (the name it is opened for, and its TLS
    server name), not on what is then asked for over it. A server that hosts several sites at
    a listed name's address, as a CDN does, can be asked for another of them."""
    WILDCARD_APEX = "wildcard_apex"
    """A wildcard name (`*.example.com`) also admits the domain itself (`example.com`)."""


@dataclass(frozen=True)
class HostNetwork:
    """What a host may reach, enforced outside the guest so that nothing in it can change it.

    Attributes:
        kind: `open` (no restriction), `blocked` (nothing at all, DNS and any metadata service
            included), or `allowlist` (only `cidrs` and `domains`).
        cidrs: The addresses an `allowlist` allows, on any port; empty otherwise.
        tolerate: The provider gaps the caller accepts for this policy (see `NetworkGap`).
        domains: The names an `allowlist` allows, over TLS to port 443 (HTTPS) and nothing
            else: a hostname, or `*.example.com` for every name under a domain (not the domain
            itself). The provider tells which name a connection is for from its TLS server
            name. That is also all a service's own sidecar carries to a listed hostname
            (`containers.egress.HOSTNAME_PORT`), so a grant means the same inside and out.
            Only a provider that can match names offers them, and each declares where its
            matching is wider than this (`HostLimits.domain_gaps`).
    """

    kind: NetworkKind
    cidrs: tuple[str, ...] = ()
    tolerate: frozenset[NetworkGap] = frozenset()
    domains: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind != "allowlist" and (self.cidrs or self.domains):
            raise ValueError(f"a {self.kind} network takes no addresses or names")
        if self.kind == "allowlist" and not (self.cidrs or self.domains):
            raise ValueError(
                "an allowlist needs an address or a name; use HostNetwork.blocked() for none"
            )
        for cidr in self.cidrs:
            ipaddress.ip_network(cidr, strict=False)
        for domain in self.domains:
            if is_ip_entry(validate_allowlist_entry(domain)):
                raise ValueError(f"{domain!r} is an address; it belongs in cidrs")

    @classmethod
    def open(cls) -> "HostNetwork":
        return cls("open")

    @classmethod
    def blocked(cls, *, tolerate: frozenset[NetworkGap] = frozenset()) -> "HostNetwork":
        return cls("blocked", tolerate=tolerate)

    @classmethod
    def only(
        cls,
        *cidrs: str,
        domains: Sequence[str] = (),
        tolerate: frozenset[NetworkGap] = frozenset(),
    ) -> "HostNetwork":
        return cls("allowlist", tuple(cidrs), tolerate, tuple(domains))


@dataclass(frozen=True)
class HostImage:
    """A machine image a host can boot from, made by `Host.snapshot`.

    Attributes:
        provider: The provider that made it (`HostLimits.provider`); no other can boot it.
        reference: The provider's own identifier for it.
        expires_at: When the provider deletes it, or None if it is kept until removed.
    """

    provider: str
    reference: str
    expires_at: datetime | None = None


@dataclass(frozen=True)
class HostRequest:
    """What to obtain.

    Attributes:
        cpus: CPUs the host must have. A provider may give more, never fewer.
        memory_mb: Memory likewise.
        disk_gb: Disk likewise, for the system, Docker's images and the containers' data.
        lifetime_s: How long the host may live. The provider ends it then, whatever the driver
            does; `HostProvider.host` cancels its block shortly before.
        network: What the host may reach.
        image: The machine image to boot, or None for the provider's base image.
        owner: Identifies the driver, recorded on the host for people listing hosts.
        driver_timeout_s: How long the host outlives a driver it has stopped hearing from: the
            block of `HostProvider.host` sends it heartbeats, and the host ends itself when
            they stop for this long (`driver_watch.py`). None leaves a host whose driver is
            gone to its lifetime.
    """

    cpus: float
    memory_mb: int
    disk_gb: int
    lifetime_s: float
    network: HostNetwork = field(default_factory=HostNetwork.blocked)
    image: HostImage | None = None
    owner: str = "behaviors"
    driver_timeout_s: float | None = DEFAULT_DRIVER_TIMEOUT_S


class StopReason(StrEnum):
    """Why a host is no longer running, in terms every provider's answer is translated to."""

    RELEASED = "released"
    """It was terminated through the provider's API, as the end of `HostProvider.host` does."""
    LIFETIME = "lifetime"
    """It reached the end of its lifetime."""
    OUT_OF_MEMORY = "out_of_memory"
    """The machine as a whole ran out of memory. A container killed inside a host that keeps
    running is Docker's to report, not the host's."""
    HOST_LOST = "host_lost"
    """The provider lost the machine: a hardware or platform failure."""
    RECLAIMED = "reclaimed"
    """The provider took the machine back (preemption)."""
    GUEST_EXIT = "guest_exit"
    """The guest ended by itself: it shut down, or the process its lifetime is tied to exited.
    A host that stopped hearing from its driver ends this way."""
    UNKNOWN = "unknown"
    """The provider says it stopped and not why, or says something this layer has no word for."""


@dataclass(frozen=True)
class HostStop:
    """Why a host stopped.

    Attributes:
        reason: The translated reason.
        detail: What the provider itself said, untranslated, for people and logs.
        exit_code: The guest's exit code, where the provider has one.
    """

    reason: StopReason
    detail: str
    exit_code: int | None = None


@dataclass(frozen=True)
class HostLimits:
    """What a provider's hosts are and can do, declared so that a request is checked against it
    before anything starts (`admission.check_request`).

    Attributes:
        provider: The provider's name, as `HostImage.provider` records it.
        platform: The image platform its hosts run (e.g. `linux/amd64`).
        max_lifetime_s: The longest lifetime a host can have, or None for no limit.
        teardown_reserve_s: How long before a host's deadline its block is cancelled.
        max_cpus: The most CPUs a host can have.
        max_memory_mb: The most memory.
        max_disk_gb: The most disk.
        networks: The network policies it enforces outside the guest, each with the gaps it
            leaves. A kind that is absent is not offered.
        snapshots: Whether `Host.snapshot` works.
        domain_gaps: The further gaps of an `allowlist` that has names
            (`HostNetwork.domains`), or None when its allowlist takes addresses only.
            `WILDCARD_APEX` counts only against an allowlist with a wildcard.
    """

    provider: str
    platform: str
    max_lifetime_s: float | None
    teardown_reserve_s: float
    max_cpus: float
    max_memory_mb: int
    max_disk_gb: int
    networks: Mapping[NetworkKind, frozenset[NetworkGap]]
    snapshots: bool
    domain_gaps: frozenset[NetworkGap] | None = None


class HostError(ContainerError):
    """A host could not be obtained, used or ended cleanly."""


class HostExpired(HostError, EnvironmentExpired):
    """The host reached its deadline: its block was cancelled and the host terminated."""


class HostStopped(HostError):
    """The host stopped under a running environment. `stop` says why."""

    def __init__(self, host_id: str, stop: HostStop) -> None:
        super().__init__(
            f"host {host_id} stopped while in use: {stop.reason.value} ({stop.detail})",
            kind=(
                AgentRunFailureKind.ENVIRONMENT_EXPIRED
                if stop.reason is StopReason.LIFETIME
                else None
            ),
        )
        self.host_id = host_id
        self.stop = stop


class Host(Protocol):
    """A running host, from `HostProvider.host`."""

    @property
    def id(self) -> str:
        """The provider's identifier for the machine, as `HostProvider.stop` takes it."""
        ...

    @property
    def expires_at(self) -> datetime:
        """When the provider ends the host, fixed when it started."""
        ...

    @property
    def egress_relay(self) -> EgressRelay | None:
        """Where the egress sidecars on this host must send what they let through, or None.

        A provider that filters a host's own route outside the guest has none. One that
        can't, and instead gives the host no route but to a relay it runs outside the guest
        (which holds the host to its `HostNetwork`), names that relay here; a sidecar told
        nothing would try to connect out directly and reach nothing."""
        ...

    async def run(
        self,
        command: Sequence[str],
        *,
        timeout_s: float = 300.0,
        input: bytes | None = None,
    ) -> ExecResult:
        """Run a command on the host itself, as root, outside any container (trusted access).
        `input` is its stdin: the way to hand it a secret."""
        ...

    def docker_connection(self) -> AbstractAsyncContextManager[DockerConnection]:
        """A connection to the host's Docker daemon, for the duration of the block. Whatever
        carries it (SSH, an exec stream) reconnects by itself, and is lost for good once the host
        has stopped. An error raised in the block comes out of it as itself, not inside an
        exception group, so a lost connection is a `DockerConnectionLost`."""
        ...

    async def snapshot(self, *, keep_s: float | None = None) -> HostImage:
        """Capture the host's disk, Docker's images included, as an image new hosts boot from.
        `keep_s` is how long the provider keeps it (None: until removed). Raises
        `UnsupportedCapabilityError` where the provider can't (`HostLimits.snapshots`)."""
        ...


class HostProvider(Protocol):
    """Obtains hosts from one compute provider."""

    @property
    def limits(self) -> HostLimits: ...

    def host(self, request: HostRequest) -> AbstractAsyncContextManager[Host]:
        """Obtain a host for the duration of the block, with its daemon answering, and terminate
        it on the way out, also when the block is cancelled.

        The request is checked against `limits` first. Shortly before the host's deadline the
        block is cancelled, the host terminated, and `HostExpired` raised. The provider ends the
        host at its deadline by itself, so a host whose driver died does not outlive it; and for
        the duration of the block the host hears from its driver, and ends itself
        `request.driver_timeout_s` after it last did."""
        ...

    async def stop(self, host_id: str) -> HostStop | None:
        """Why the host stopped, or None while it is running. A provider that can't tell a
        cause apart reports the nearest reason it can, or `UNKNOWN`."""
        ...
