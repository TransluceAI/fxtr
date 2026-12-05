"""Modal as a `HostProvider`: each host is one VM sandbox from `vms.py`, whose entrypoint is
`dockerd`.

This module only translates. What a `HostRequest` asks for becomes Modal's terms:

* **Size.** Modal reads a single CPU or memory number as a reservation the sandbox may exceed, and
  bills for what it uses. A pair is a reservation and a hard limit, so the request's numbers are
  passed as pairs of the same value: the host has exactly what was asked for. Disk is not
  configurable: every VM has 512 GB.
* **Network.** `blocked` is `block_network=True`: the VM has no network interface at all. An
  `allowlist` is Modal's two outbound allowlists, enforced outside the VM and combined as a
  union: its addresses are `outbound_cidr_allowlist` (any port and protocol), and its names
  are `outbound_domain_allowlist`, which lets through a TLS connection to port 443 whose
  server name is listed and connects it to that name's own address, wherever the VM aimed it.
  Plain HTTP to a listed name, and TLS on another port, are refused. Three things stay wider
  than a request asks, each declared as a gap that a request has to accept by name. Modal's
  own resolver answers for any name under either list (`PROVIDER_DNS`). Only the server name
  is matched, so a request inside the connection can ask a CDN at a listed name's address for
  another site it hosts: with only `pypi.org` listed, a request naming `www.python.org` inside
  a connection to `pypi.org` was served that site (`DOMAIN_FRONTING`). And a wildcard takes in
  the domain itself: `*.python.org` admitted `python.org` (`WILDCARD_APEX`). All of this is
  as measured on VM sandboxes with Modal's client 1.6.4; IPv6 was not measured, since a VM
  has none. `open` is an allowlist of every address.
* **Lifetime.** The sandbox's `timeout`, which Modal enforces whether or not the driver is alive,
  up to its cap of 24 hours. The host's block is cancelled `TEARDOWN_RESERVE_S` before it.
* **A lost driver.** `ModalVms.boot`'s watch: the VM ends its own `dockerd`, and so itself, when
  the driver's heartbeats stop for the request's `driver_timeout_s`. Modal reports that as the
  entrypoint's exit.
* **The daemon.** There is no SSH: the driver reaches `dockerd` over exec streams
  (`forwarder.py`), which work in every network mode.
* **Images.** A snapshot of the VM's filesystem, `/var/lib/docker` included, is a Modal image
  new sandboxes boot from.
* **Stop reasons.** Modal reports a timeout and a termination through the API as such. Running
  out of memory is not reported: a VM whose entrypoint is killed for it ends like any other
  failed entrypoint. The other statuses its client defines are translated by name.
"""

import contextlib
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import anyio

from behaviors.rollouts.agents.containers.compose_cli import DockerConnection
from behaviors.rollouts.agents.containers.interfaces import ExecResult
from behaviors.rollouts.agents.hosts.admission import check_request
from behaviors.rollouts.agents.hosts.images import SnapshotRecord
from behaviors.rollouts.agents.hosts.interfaces import (
    Host,
    HostError,
    HostExpired,
    HostImage,
    HostLimits,
    HostNetwork,
    HostRequest,
    HostStop,
    NetworkGap,
    StopReason,
)
from behaviors.rollouts.agents.modal_vm.vms import (
    DISK_GB,
    MAX_TIMEOUT_S,
    ModalVm,
    ModalVmError,
    ModalVms,
    VmFinish,
    call,
    call_settled,
)

if TYPE_CHECKING:
    import modal

PROVIDER = "modal"
# A stop takes up to 30 seconds to take effect when the entrypoint ignores signals.
TEARDOWN_RESERVE_S = 60.0
TAG_ROLE = "behaviors-role"
TAG_OWNER = "behaviors-owner"
TAG_EXPIRES_AT = "behaviors-expires-at"
ROLE = "docker-host"
_EVERYWHERE = "0.0.0.0/0"
# Modal's status for a finished sandbox, by name, as far as each can be translated. `TIMEOUT`,
# `TERMINATED`, `SUCCESS` and `FAILURE` are what its API returned when each was caused on
# purpose; the rest have not been seen and are translated from their names alone.
_STATUS_REASONS = {
    "TIMEOUT": StopReason.LIFETIME,
    "IDLE_TIMEOUT": StopReason.LIFETIME,
    "TERMINATED": StopReason.RELEASED,
    "SUCCESS": StopReason.GUEST_EXIT,
    "FAILURE": StopReason.GUEST_EXIT,
    "KERNEL_OOM_KILL": StopReason.OUT_OF_MEMORY,
    "MEMORY_MANAGER_EVICTION": StopReason.OUT_OF_MEMORY,
    "MEMORY_THRASHING_EVICTION": StopReason.OUT_OF_MEMORY,
    "INTERNAL_FAILURE": StopReason.HOST_LOST,
    "INIT_FAILURE": StopReason.HOST_LOST,
}


def _network_arguments(network: HostNetwork) -> dict[str, Any]:
    if network.kind == "blocked":
        return {"block_network": True}
    if network.kind == "allowlist":
        # Each list is passed only when it has entries: one list alone already refuses
        # everything it doesn't name, and both together allow what either names.
        arguments: dict[str, Any] = {}
        if network.cidrs:
            arguments["outbound_cidr_allowlist"] = list(network.cidrs)
        if network.domains:
            arguments["outbound_domain_allowlist"] = list(network.domains)
        return arguments
    return {"outbound_cidr_allowlist": [_EVERYWHERE]}


def classify_stop(finish: VmFinish | None) -> HostStop | None:
    """Why a sandbox stopped, in the host layer's terms; None while it runs."""
    if finish is None:
        return None
    reason = _STATUS_REASONS.get(finish.status, StopReason.UNKNOWN)
    return HostStop(reason, finish.describe(), finish.exit_code)


@dataclass(frozen=True)
class ModalHost:
    """A Modal VM sandbox as a `Host`."""

    vm: ModalVm
    expires_at: datetime

    @property
    def id(self) -> str:
        return self.vm.id

    @property
    def egress_relay(self) -> None:
        """None: Modal filters the VM's own route, so the sidecars connect out directly."""
        return None

    async def run(
        self, command: Sequence[str], *, timeout_s: float = 300.0, input: bytes | None = None
    ) -> ExecResult:
        try:
            return await self.vm.exec(command, timeout_s=timeout_s, input=input)
        except ModalVmError as exc:
            raise HostError(str(exc)) from exc

    def docker_connection(self) -> AbstractAsyncContextManager[DockerConnection]:
        return self.vm.docker_connection()

    async def snapshot(self, *, keep_s: float | None = None) -> HostImage:
        ttl = int(keep_s) if keep_s is not None else None
        try:
            image_id = await self.vm.snapshot(ttl_s=ttl)
        except ModalVmError as exc:
            raise HostError(str(exc)) from exc
        expires_at = datetime.now(UTC) + timedelta(seconds=ttl) if ttl is not None else None
        return HostImage(PROVIDER, image_id, expires_at)


@dataclass(frozen=True)
class ModalHosts:
    """Obtains hosts as Modal VM sandboxes.

    Attributes:
        vms: The Modal app (and environment) the sandboxes belong to.
        base_image: The machine image hosts boot when a request names none (default:
            `image.host_image`).
        max_cpus: The most CPUs a request may ask for. The default is the largest size tried
            on Modal, not a limit Modal publishes.
        max_memory_mb: The most memory, likewise.
    """

    vms: ModalVms = field(default_factory=ModalVms)
    base_image: "modal.Image | None" = None
    max_cpus: float = 16
    max_memory_mb: int = 65536

    @property
    def limits(self) -> HostLimits:
        return HostLimits(
            provider=PROVIDER,
            platform="linux/amd64",
            max_lifetime_s=MAX_TIMEOUT_S,
            teardown_reserve_s=TEARDOWN_RESERVE_S,
            max_cpus=self.max_cpus,
            max_memory_mb=self.max_memory_mb,
            max_disk_gb=DISK_GB,
            networks={
                "open": frozenset(),
                "blocked": frozenset(),
                "allowlist": frozenset({NetworkGap.PROVIDER_DNS}),
            },
            snapshots=True,
            domain_gaps=frozenset({NetworkGap.DOMAIN_FRONTING, NetworkGap.WILDCARD_APEX}),
        )

    @contextlib.asynccontextmanager
    async def host(self, request: HostRequest) -> AsyncIterator[Host]:
        check_request(self.limits, request)
        expires_at = datetime.now(UTC) + timedelta(seconds=request.lifetime_s)
        lifetime = anyio.CancelScope(
            deadline=anyio.current_time() + request.lifetime_s - TEARDOWN_RESERVE_S
        )
        booted: ModalHost | None = None
        with lifetime:
            try:
                async with self.vms.boot(
                    image=request.image.reference if request.image is not None else self.base_image,
                    cpu=(request.cpus, request.cpus),
                    memory_mb=(request.memory_mb, request.memory_mb),
                    timeout_s=int(request.lifetime_s),
                    tags={
                        TAG_ROLE: ROLE,
                        TAG_OWNER: request.owner,
                        TAG_EXPIRES_AT: expires_at.isoformat(timespec="seconds"),
                    },
                    driver_timeout_s=request.driver_timeout_s,
                    **_network_arguments(request.network),
                ) as vm:
                    booted = ModalHost(vm, expires_at)
                    yield booted
            except ModalVmError as exc:
                if booted is not None:  # raised in the block, not by the boot
                    raise
                raise HostError(str(exc)) from exc
        if lifetime.cancelled_caught:
            name = booted.id if booted is not None else "(not ready)"
            raise HostExpired(
                f"host {name} reached its deadline ({expires_at:%H:%M:%S} UTC); its block was "
                "cancelled and the host terminated"
            )

    async def stop(self, host_id: str) -> HostStop | None:
        return classify_stop(await self.vms.finished(host_id))


@dataclass(frozen=True)
class ModalSnapshotIndex:
    """A `SnapshotIndex` kept in a Modal Dict, so every driver using the same Modal environment
    finds the snapshots any of them prepared.

    Attributes:
        name: The Dict's name, created if it doesn't exist.
        environment_name: The Modal environment, or None for the configured default.
    """

    name: str = "behaviors-docker-host-snapshots"
    environment_name: str | None = None

    def _dict(self) -> Any:
        import modal

        return modal.Dict.from_name(
            self.name, create_if_missing=True, environment_name=self.environment_name
        )

    async def get(self, key: str) -> SnapshotRecord | None:
        text = await call(lambda: self._dict().get(key))
        return SnapshotRecord.from_json(text) if isinstance(text, str) else None

    async def put(self, key: str, record: SnapshotRecord) -> None:
        await call_settled(lambda: self._dict().put(key, record.to_json()))
