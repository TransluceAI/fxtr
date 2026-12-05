"""EC2 as a `HostProvider`: each host is one lease (`lease.py`) of an installation's instance.

What a `HostRequest` asks for is turned into EC2's terms here:

* **Size.** EC2 sells instance types, not CPUs and memory, so the provider is configured with one
  (`instance`) and serves any request that fits it. A host may be larger than asked, never
  smaller.
* **Network.** The installation has two networks, and a request picks between them: `blocked`
  leases a `RUNTIME` host and `open` a `BUILD` host (`bootstrap.HostProfile`). A runtime host is
  not fully cut off: it reaches the account's registry, and the storage behind it, through the
  VPC's endpoints. That is declared as a gap of the blocked policy, so a request has to accept it
  by name. Names are not a gap: the runtime VPC's DNS firewall answers only for the registry's
  names and the hosts' own (`template.py`). An `allowlist` is a runtime host and a relay: a
  security group takes addresses, not names, so the host is given no route but the registry
  and the port of a relay on a second instance leased for it alone, which holds it to the
  allowlist from outside (`relay.py`) and which the host names as its `egress_relay`. The
  relay carries a name as TLS on port 443 and an address on any port, as a sidecar does; it
  can't see a request inside TLS for another site at a listed name's address, which is
  declared as a gap. It also answers DNS for the names it carries, since the runtime VPC's
  resolver answers a workload for none of them, and for no other name. It is offered only
  when the provider is configured with a relay instance type.
* **Lifetime.** The lease's deadline. EC2 has no lifetime limit of its own; the host's power-off
  timer and the installation's janitor end a host whose driver is gone. A lease that reaches its
  deadline raises `LeaseExpired`, which `host` turns into the layer's `HostExpired`, so the lease
  module needn't know this layer. A relay's deadline is fixed when it is launched, before its
  host's, so its lease is longer by the time the host may still take to start (the relay's own
  start, and the host's wait for EC2 capacity); `host` checks the two deadlines once both
  exist, and hands out no host that would outlive its relay.
* **Capacity.** Every instance is charged to the driver's budget before it is launched
  (`capacity.py`). A host and its relay are reserved together, so that environments waiting for
  capacity never each hold a relay while none of them can get a host.
* **A lost driver.** The lease's driver watch (`lease.py`): the host powers itself off when the
  lease's heartbeats stop for the request's `driver_timeout_s`. EC2 reports that as a shutdown
  from inside the guest.
* **Images.** A lease can't be snapshotted; images reach a runtime host from ECR
  (`provider.EcrImages`).
* **Stop reasons.** EC2's `StateReason` names a reclaimed Spot instance, a shutdown from inside
  the guest and a termination through the API. A lifetime that ran out looks like one of the
  last two (the host's own power-off, or the janitor's API call), so it is recognised by when the
  instance stopped: at or after the lease's `expires-at` tag, less the teardown reserve, is the
  lifetime. When it stopped is the time in EC2's `StateTransitionReason`; only when that has none
  is the time of the question used instead. A scheduled retirement and an internal error at
  launch are reported as a lost host; a host that fails abruptly has no code, and nor does
  running out of memory, so those are reported as `UNKNOWN` or a shutdown.
"""

import contextlib
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from behaviors.rollouts.agents.containers.compose_cli import DockerConnection
from behaviors.rollouts.agents.containers.egress import RELAY_PORT, EgressRelay
from behaviors.rollouts.agents.containers.errors import UnsupportedCapabilityError
from behaviors.rollouts.agents.containers.interfaces import ExecResult
from behaviors.rollouts.agents.ec2 import aws, names
from behaviors.rollouts.agents.ec2.bootstrap import HostProfile
from behaviors.rollouts.agents.ec2.capacity import Allocation, CapacityRegistry, InstanceShape
from behaviors.rollouts.agents.ec2.lease import (
    TEARDOWN_RESERVE_S,
    Ec2HostLease,
    HostConfig,
    LeaseError,
    LeaseExpired,
    StackInfo,
    lease_host,
)
from behaviors.rollouts.agents.ec2.relay import start_relay
from behaviors.rollouts.agents.hosts.admission import check_request
from behaviors.rollouts.agents.hosts.interfaces import (
    Host,
    HostExpired,
    HostImage,
    HostLimits,
    HostNetwork,
    HostRequest,
    HostStop,
    NetworkGap,
    StopReason,
)

if TYPE_CHECKING:
    import boto3

PROVIDER = "ec2"
# What a runtime host still reaches: ECR, and S3 behind it, through the VPC's endpoints.
RUNTIME_GAPS = frozenset({NetworkGap.PROVIDER_REGISTRY})
# What the relay leaves wider than an allowlist with names asks.
RELAY_DOMAIN_GAPS = frozenset({NetworkGap.DOMAIN_FRONTING})
# A relay's deadline is at least this long after its host's, so the host's deadline is the one
# that ends an environment.
_RELAY_LIFETIME_MARGIN_S = 600.0
# How long a relay is given to boot and start before its host's lease begins. A relay takes a
# few minutes; the waits a lease's stages and the relay's start allow add up to a little less
# than this.
_RELAY_START_S = 2400.0
# A gp3 root volume's largest size.
_MAX_ROOT_VOLUME_GB = 16384
# How far before `expires-at` a stop still counts as the lifetime: the lease tears down this
# long before its deadline, and the host's clock isn't the API's.
_LIFETIME_SLACK = timedelta(seconds=TEARDOWN_RESERVE_S + 60)
_PROFILES: dict[str, HostProfile] = {
    "blocked": HostProfile.RUNTIME,
    "open": HostProfile.BUILD,
    "allowlist": HostProfile.RUNTIME,
}
_TRANSITION_TIME = re.compile(r"\((\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) GMT\)")
_STOPPED_STATES = frozenset({"shutting-down", "terminated", "stopping", "stopped"})
_RECLAIMED = frozenset({"Server.SpotInstanceTermination", "Server.SpotInstanceShutdown"})
_HOST_LOST = frozenset({"Server.InternalError", "Server.ScheduledStop", "Client.InternalError"})

LeaseHost = Callable[[HostConfig, Allocation], AbstractAsyncContextManager[Ec2HostLease]]
StartRelay = Callable[[Ec2HostLease, HostNetwork, int], Awaitable[None]]


@dataclass(frozen=True)
class Ec2Host:
    """A leased EC2 instance as a `Host`.

    Attributes:
        lease: The instance.
        egress_relay: The relay that holds the host to an allowlist, when it has one.
    """

    lease: Ec2HostLease
    egress_relay: EgressRelay | None = None

    @property
    def id(self) -> str:
        return self.lease.instance_id

    @property
    def expires_at(self) -> datetime:
        return self.lease.expires_at

    async def run(
        self, command: Sequence[str], *, timeout_s: float = 300.0, input: bytes | None = None
    ) -> ExecResult:
        return await self.lease.run(["sudo", "-n", *command], timeout_s=timeout_s, input=input)

    def docker_connection(self) -> AbstractAsyncContextManager[DockerConnection]:
        return self.lease.docker_connection()

    async def snapshot(self, *, keep_s: float | None = None) -> HostImage:
        raise UnsupportedCapabilityError(
            "an EC2 lease can't be snapshotted; its images come from the registry"
        )


def classify_stop(instance: Any, *, now: datetime | None = None) -> HostStop | None:
    """Translate one `DescribeInstances` entry: None while the instance runs, else why it
    stopped (see the module docstring). `now` is when the question is asked."""
    state = instance.get("State", {}).get("Name", "")
    if state not in _STOPPED_STATES:
        return None
    reason = instance.get("StateReason", {})
    code = reason.get("Code", "")
    detail = ": ".join(part for part in (code, reason.get("Message", "")) if part) or state
    tags = _tags(instance)
    if code in _RECLAIMED:
        return HostStop(StopReason.RECLAIMED, detail)
    if code in _HOST_LOST:
        return HostStop(StopReason.HOST_LOST, detail)
    expires_at = _parse_time(tags.get(names.TAG_EXPIRES_AT, ""))
    stopped_at = transition_time(instance) or now or datetime.now(UTC)
    if expires_at is not None and stopped_at >= expires_at - _LIFETIME_SLACK:
        return HostStop(StopReason.LIFETIME, f"{detail} (expires-at {expires_at.isoformat()})")
    if code == "Client.UserInitiatedShutdown":
        return HostStop(StopReason.RELEASED, detail)
    if code == "Client.InstanceInitiatedShutdown":
        return HostStop(StopReason.GUEST_EXIT, detail)
    return HostStop(StopReason.UNKNOWN, detail)


def transition_time(instance: Any) -> datetime | None:
    """When the instance last changed state, from EC2's `StateTransitionReason` (e.g. `User
    initiated (2026-11-19 22:13:45 GMT)`), or None if it gives no time."""
    found = _TRANSITION_TIME.search(str(instance.get("StateTransitionReason", "")))
    if found is None:
        return None
    return datetime.strptime(found.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)


def _tags(instance: Any) -> dict[str, str]:
    return {tag.get("Key", ""): tag.get("Value", "") for tag in instance.get("Tags", [])}


def _parse_time(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None


def _check_relay_outlives(relay: Ec2HostLease, host: Ec2HostLease) -> None:
    """Refuse a host whose relay would reach its deadline first: the relay's deadline ends the
    whole environment, so the host would be cut short of the lifetime it was leased for."""
    short_by = (host.expires_at + timedelta(seconds=_RELAY_LIFETIME_MARGIN_S)) - relay.expires_at
    if short_by > timedelta(0):
        raise LeaseError(
            f"host {host.instance_id} was leased until {host.expires_at:%H:%M:%S} UTC, but its "
            f"egress relay {relay.instance_id} only until {relay.expires_at:%H:%M:%S} UTC, "
            f"{int(short_by.total_seconds())}s short of outliving it by "
            f"{int(_RELAY_LIFETIME_MARGIN_S)}s: the host took longer to start than its relay's "
            "lease allows for"
        )


@dataclass(frozen=True)
class Ec2Hosts:
    """Leases hosts from one installation.

    Attributes:
        session: Acts as the installation's driver role.
        stack: The installation.
        capacity: The driver's host budget; every host is charged to it before it is launched.
        instance: The instance type every host is, and its size.
        image_id: The machine image hosts boot when a request names none.
        lease: Leases a host for a config and an allocation (default: `lease.lease_host`).
        relay_instance: The instance type of a host's egress relay, and its size; None offers
            no `allowlist` network.
        relay_image_id: The machine image a relay boots (default: `image_id`, which fits a
            relay instance type of the same architecture).
        start_relay: Starts the relay on its lease (default: `relay.start_relay`).
    """

    session: "boto3.Session"
    stack: StackInfo
    capacity: CapacityRegistry
    instance: InstanceShape
    image_id: str
    lease: LeaseHost | None = None
    relay_instance: InstanceShape | None = None
    relay_image_id: str | None = None
    start_relay: StartRelay | None = None

    @property
    def limits(self) -> HostLimits:
        return HostLimits(
            provider=PROVIDER,
            platform=self.instance.platform,
            max_lifetime_s=None,
            teardown_reserve_s=TEARDOWN_RESERVE_S,
            max_cpus=self.instance.vcpus,
            max_memory_mb=self.instance.memory_mb,
            max_disk_gb=_MAX_ROOT_VOLUME_GB,
            networks={
                "blocked": RUNTIME_GAPS,
                "open": frozenset(),
                **({"allowlist": RUNTIME_GAPS} if self.relay_instance is not None else {}),
            },
            snapshots=False,
            domain_gaps=RELAY_DOMAIN_GAPS if self.relay_instance is not None else None,
        )

    def config(self, request: HostRequest, *, relay: EgressRelay | None = None) -> HostConfig:
        """The lease a request amounts to. `relay` is the relay of a host with an allowlist,
        the one thing besides the registry its lease may reach."""
        check_request(self.limits, request)
        return HostConfig(
            _PROFILES[request.network.kind],
            self.instance.instance_type,
            request.image.reference if request.image is not None else self.image_id,
            deadline_s=request.lifetime_s,
            root_volume_gb=request.disk_gb,
            owner=request.owner,
            driver_timeout_s=request.driver_timeout_s,
            egress_to=((relay.address, relay.port),) if relay is not None else (),
            dns_to=(relay.address,) if relay is not None and relay.resolves else (),
        )

    def relay_config(self, request: HostRequest) -> HostConfig:
        """The lease of the relay that serves `request`'s host. Its clock starts before the
        host's, by the relay's own start and by however long the host's lease then waits for
        EC2 capacity, so its deadline allows for both, and for the margin after them."""
        assert self.relay_instance is not None
        host = self.config(request)
        return HostConfig(
            HostProfile.RELAY,
            self.relay_instance.instance_type,
            self.relay_image_id if self.relay_image_id is not None else self.image_id,
            deadline_s=(
                host.deadline_s + _RELAY_START_S + host.capacity_wait_s + _RELAY_LIFETIME_MARGIN_S
            ),
            # The host image's own size (a root volume can't be smaller than its image).
            owner=request.owner,
            driver_timeout_s=request.driver_timeout_s,
        )

    @contextlib.asynccontextmanager
    async def host(self, request: HostRequest) -> AsyncIterator[Host]:
        check_request(self.limits, request)
        try:
            if request.network.kind == "allowlist":
                async with self._host_with_relay(request) as host:
                    yield host
            else:
                async with self.capacity.hold(self.instance) as allocation:
                    async with self._lease(self.config(request), allocation) as lease:
                        yield Ec2Host(lease)
        except LeaseExpired as expired:
            raise HostExpired(str(expired)) from expired

    @contextlib.asynccontextmanager
    async def _host_with_relay(self, request: HostRequest) -> AsyncIterator[Ec2Host]:
        """A host held to `request`'s allowlist by a relay on an instance of its own. Both are
        reserved before either is launched; the relay is launched and started first (the host's
        lease names its address) and terminated last."""
        assert self.relay_instance is not None
        start = self.start_relay if self.start_relay is not None else start_relay
        shapes = (self.relay_instance, self.instance)
        async with self.capacity.hold_together(shapes) as (relay_allocation, host_allocation):
            async with self._lease(self.relay_config(request), relay_allocation) as relay_lease:
                await start(relay_lease, request.network, RELAY_PORT)
                relay = EgressRelay(relay_lease.address, RELAY_PORT, resolves=True)
                config = self.config(request, relay=relay)
                async with self._lease(config, host_allocation) as lease:
                    _check_relay_outlives(relay_lease, lease)
                    # The relay's ports are closed to everything until its host exists.
                    source = f"{lease.address}/32"
                    await relay_lease.allow_ingress(source, relay.port)
                    for protocol in ("tcp", "udp"):
                        await relay_lease.allow_ingress(source, 53, protocol)
                    yield Ec2Host(lease, relay)

    def _lease(
        self, config: HostConfig, allocation: Allocation
    ) -> AbstractAsyncContextManager[Ec2HostLease]:
        if self.lease is not None:
            return self.lease(config, allocation)
        return lease_host(self.session, self.stack, config, allocation=allocation)

    async def stop(self, host_id: str) -> HostStop | None:
        ec2 = aws.client(self.session, "ec2")
        found = await aws.call(ec2.describe_instances, InstanceIds=[host_id])
        for reservation in found.get("Reservations", []):
            for instance in reservation.get("Instances", []):
                return classify_stop(instance)
        return HostStop(StopReason.UNKNOWN, f"EC2 no longer lists {host_id}")
