"""EC2 as a host provider, without AWS: how a request becomes a lease, what the installation's
networks can and can't promise, and how EC2's state reasons are translated."""

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import anyio
import pytest

from behaviors.rollouts.agents.containers import (
    EgressRelay,
    ExecResult,
    UnsupportedCapabilityError,
)
from behaviors.rollouts.agents.containers.compose_cli import DockerCommandError
from behaviors.rollouts.agents.containers.egress import EGRESS_SIDECAR_IMAGE, RELAY_PORT
from behaviors.rollouts.agents.ec2 import names
from behaviors.rollouts.agents.ec2.bootstrap import HostProfile
from behaviors.rollouts.agents.ec2.capacity import (
    AdmissionError,
    Allocation,
    CapacityRegistry,
    InstanceShape,
)
from behaviors.rollouts.agents.ec2.hosts import (
    RELAY_DOMAIN_GAPS,
    RUNTIME_GAPS,
    Ec2Host,
    Ec2Hosts,
    classify_stop,
)
from behaviors.rollouts.agents.ec2.lease import HostConfig, LeaseError, LeaseExpired, StackInfo
from behaviors.rollouts.agents.ec2.relay import CONTAINER, start_relay
from behaviors.rollouts.agents.failures import AgentRunFailureKind
from behaviors.rollouts.agents.hosts import (
    HostExpired,
    HostImage,
    HostNetwork,
    HostRequest,
    NetworkGap,
    StopReason,
)

pytestmark = pytest.mark.anyio

LARGE = InstanceShape("m7i.large", 2, 8192)
SMALL = InstanceShape("t3.small", 2, 2048)
# An allowlist as the host layer compiles one for EC2: the registry and fronting accepted.
LISTED = HostNetwork.only(
    "10.9.0.0/16", domains=("pypi.org",), tolerate=RUNTIME_GAPS | RELAY_DOMAIN_GAPS
)
STACK = StackInfo(
    stack="behaviors-ec2",
    runtime_vpc="vpc-runtime",
    build_vpc="vpc-build",
    runtime_subnets=("subnet-a",),
    build_subnets=("subnet-c",),
    endpoint_security_group="sg-endpoints",
    driver_role="arn:aws:iam::111122223333:role/driver",
    records_bucket="records",
    installation_id="installation-1",
)
RUNTIME = HostNetwork.blocked(tolerate=RUNTIME_GAPS)
EXPIRES = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
STARTED = EXPIRES - timedelta(hours=2)


def _hosts(**options: Any) -> Ec2Hosts:
    return Ec2Hosts(
        session=cast(Any, options.pop("session", None)),
        stack=STACK,
        capacity=options.pop("capacity", CapacityRegistry(max_vcpus=8, min_launch_interval_s=0.0)),
        instance=LARGE,
        image_id="ami-base",
        **options,
    )


def _request(**changes: Any) -> HostRequest:
    return HostRequest(
        **{
            "cpus": 2,
            "memory_mb": 8192,
            "disk_gb": 100,
            "lifetime_s": 7200.0,
            "network": RUNTIME,
            **changes,
        }
    )


# --- a request in EC2's terms -------------------------------------------------------------------


def test_a_blocked_request_is_a_runtime_lease_of_the_configured_instance() -> None:
    config = _hosts().config(_request(owner="sweep-7"))
    assert config == HostConfig(
        HostProfile.RUNTIME,
        "m7i.large",
        "ami-base",
        deadline_s=7200.0,
        root_volume_gb=100,
        owner="sweep-7",
    )


def test_an_open_request_is_a_build_lease() -> None:
    assert _hosts().config(_request(network=HostNetwork.open())).profile is HostProfile.BUILD


def test_a_request_may_name_its_machine_image() -> None:
    config = _hosts().config(_request(image=HostImage("ec2", "ami-custom")))
    assert config.image_id == "ami-custom"


def test_a_smaller_request_gets_the_whole_instance() -> None:
    """EC2 sells instance types: a request that fits is served by the configured one."""
    assert _hosts().config(_request(cpus=1, memory_mb=1024)).instance_type == "m7i.large"


def test_a_request_larger_than_the_instance_is_refused() -> None:
    with pytest.raises(UnsupportedCapabilityError, match="4 CPUs is over its 2"):
        _hosts().config(_request(cpus=4))


def test_a_runtime_host_is_not_handed_out_as_fully_blocked() -> None:
    """A runtime host reaches the registry, so a caller asking for a blocked network has to say
    that is acceptable. Accepting some other gap doesn't."""
    with pytest.raises(UnsupportedCapabilityError, match="leaves provider_registry reachable"):
        _hosts().config(_request(network=HostNetwork.blocked()))
    other = HostNetwork.blocked(tolerate=frozenset({NetworkGap.PROVIDER_DNS}))
    with pytest.raises(UnsupportedCapabilityError, match="leaves provider_registry reachable"):
        _hosts().config(_request(network=other))


def test_an_allowlist_is_not_offered_without_a_relay_instance() -> None:
    with pytest.raises(UnsupportedCapabilityError, match="no allowlist network policy"):
        _hosts().config(_request(network=HostNetwork.only("10.0.0.1/32")))


def test_an_allowlist_is_a_runtime_lease_that_reaches_its_relay() -> None:
    """With a relay instance type, an allowlist is offered: the host is a runtime lease whose
    one route besides the registry is its relay, and the relay's lease is small, in the open
    network, and long enough to outlive a host that starts after it (the relay's start, the
    host's wait for EC2 capacity, and a margin), so that the host's deadline is the one that
    counts."""
    hosts = _hosts(relay_instance=SMALL)
    limits = hosts.limits
    assert limits.networks["allowlist"] == RUNTIME_GAPS, "the host still reaches the registry"
    assert limits.domain_gaps == frozenset({NetworkGap.DOMAIN_FRONTING})
    request = _request(network=LISTED, owner="sweep-7", driver_timeout_s=120.0)
    relay = EgressRelay("203.0.113.7", RELAY_PORT, resolves=True)
    config = hosts.config(request, relay=relay)
    assert config.profile is HostProfile.RUNTIME
    assert config.egress_to == (("203.0.113.7", RELAY_PORT),)
    assert config.dns_to == ("203.0.113.7",), "the relay is where its workloads' names resolve"
    plain = hosts.config(_request())
    assert (plain.egress_to, plain.dns_to) == ((), ())
    relay_config = hosts.relay_config(request)
    assert relay_config == HostConfig(
        HostProfile.RELAY,
        "t3.small",
        "ami-base",
        deadline_s=7200.0 + 2400.0 + 1800.0 + 600.0,
        owner="sweep-7",
        driver_timeout_s=120.0,
    )
    assert _hosts(relay_instance=SMALL, relay_image_id="ami-relay").relay_config(
        request
    ).image_id == ("ami-relay")


def test_names_on_an_allowlist_need_the_relays_gap_accepted() -> None:
    hosts = _hosts(relay_instance=SMALL)
    unaccepted = HostNetwork.only(domains=("pypi.org",), tolerate=RUNTIME_GAPS)
    with pytest.raises(UnsupportedCapabilityError, match="leaves domain_fronting reachable"):
        hosts.config(_request(network=unaccepted))
    hosts.config(_request(network=HostNetwork.only("10.0.0.1/32", tolerate=RUNTIME_GAPS)))
    wildcard = HostNetwork.only(
        domains=("*.pythonhosted.org",), tolerate=RUNTIME_GAPS | RELAY_DOMAIN_GAPS
    )
    hosts.config(_request(network=wildcard))  # the relay's wildcards leave the domain itself out


def test_the_limits_say_what_ec2_hosts_cannot_do() -> None:
    limits = _hosts().limits
    assert limits.max_lifetime_s is None
    assert (limits.max_cpus, limits.max_memory_mb) == (2, 8192)
    assert not limits.snapshots
    assert set(limits.networks) == {"blocked", "open"} and limits.domain_gaps is None


# --- the lease ----------------------------------------------------------------------------------


async def test_a_host_is_charged_to_capacity_and_leased_for_the_block() -> None:
    capacity = CapacityRegistry(max_vcpus=8, min_launch_interval_s=0.0)
    log: list[str] = []

    class _Lease:
        instance_id = "i-1"
        expires_at = EXPIRES

    @contextlib.asynccontextmanager
    async def lease(config: HostConfig, allocation: Allocation) -> AsyncIterator[Any]:
        log.append(f"lease {config.profile.value} {allocation.shape.instance_type}")
        capacity.bind(
            allocation, lease_id="lease-1", token="lease-1-0", subnet="subnet-a", expires_at=EXPIRES
        )
        capacity.sending(allocation)
        capacity.launched(allocation, "i-1")
        try:
            yield _Lease()
        finally:
            capacity.terminated(allocation)
            log.append("terminate")

    async with _hosts(capacity=capacity, lease=lease).host(_request()) as host:
        assert (host.id, host.expires_at) == ("i-1", EXPIRES)
        assert capacity.in_use() == 2
    assert log == ["lease runtime m7i.large", "terminate"]
    assert capacity.in_use() == 0


async def test_an_allowlisted_host_is_two_leases_the_relay_first_and_last() -> None:
    """The relay is leased and started before the host exists, the host's lease is told the
    relay's address, the relay's port is opened to the host alone, and the host is terminated
    before its relay. Both are charged to capacity."""
    capacity = CapacityRegistry(max_vcpus=8, min_launch_interval_s=0.0)
    log: list[str] = []
    addresses = {HostProfile.RELAY: "203.0.113.7", HostProfile.RUNTIME: "198.51.100.9"}

    class _Lease:
        def __init__(self, config: HostConfig) -> None:
            self.config = config
            self.instance_id = f"i-{config.profile.value}"
            self.address = addresses[config.profile]
            self.expires_at = STARTED + timedelta(seconds=config.deadline_s)

        async def allow_ingress(self, cidr: str, port: int, protocol: str = "tcp") -> None:
            log.append(f"{self.config.profile.value} lets {cidr} reach {port}/{protocol}")

    @contextlib.asynccontextmanager
    async def lease(config: HostConfig, allocation: Allocation) -> AsyncIterator[Any]:
        if config.profile is HostProfile.RELAY:
            assert capacity.in_use() == 4, "both are charged before either is launched"
        log.append(
            f"lease {config.profile.value} {allocation.shape.instance_type} to "
            f"{config.egress_to} dns {config.dns_to}"
        )
        capacity.bind(
            allocation,
            lease_id=f"lease-{config.profile.value}",
            token=f"lease-{config.profile.value}-0",
            subnet="subnet-a",
            expires_at=EXPIRES,
        )
        capacity.sending(allocation)
        capacity.launched(allocation, f"i-{config.profile.value}")
        try:
            yield _Lease(config)
        finally:
            capacity.terminated(allocation)
            log.append(f"terminate {config.profile.value}")

    async def start(relay_lease: Any, network: HostNetwork, port: int) -> None:
        log.append(f"relay on {relay_lease.instance_id} for {network.domains} at {port}")

    hosts = _hosts(capacity=capacity, lease=lease, relay_instance=SMALL, start_relay=start)
    async with hosts.host(_request(network=LISTED)) as host:
        assert host.id == "i-runtime"
        assert host.egress_relay == EgressRelay("203.0.113.7", RELAY_PORT, resolves=True)
        assert capacity.in_use() == 4, "the host and its relay"
        log.append("in use")
    assert log == [
        "lease relay t3.small to () dns ()",
        f"relay on i-relay for ('pypi.org',) at {RELAY_PORT}",
        f"lease runtime m7i.large to (('203.0.113.7', {RELAY_PORT}),) dns ('203.0.113.7',)",
        f"relay lets 198.51.100.9/32 reach {RELAY_PORT}/tcp",
        "relay lets 198.51.100.9/32 reach 53/tcp",
        "relay lets 198.51.100.9/32 reach 53/udp",
        "in use",
        "terminate runtime",
        "terminate relay",
    ]
    assert capacity.in_use() == 0
    log.clear()
    async with hosts.host(_request()) as plain:
        assert plain.egress_relay is None
    assert log == ["lease runtime m7i.large to () dns ()", "terminate runtime"]


class _TimedLease:
    """A lease whose clock starts when it is handed over, as a real one's starts at launch."""

    def __init__(self, config: HostConfig, clock: list[datetime]) -> None:
        self.config = config
        self.instance_id = f"i-{config.profile.value}"
        self.address = "203.0.113.7" if config.profile is HostProfile.RELAY else "198.51.100.9"
        self.expires_at = clock[0] + timedelta(seconds=config.deadline_s)

    async def allow_ingress(self, cidr: str, port: int, protocol: str = "tcp") -> None:
        pass


def _timed_leases(
    capacity: CapacityRegistry, clock: list[datetime], *, host_starts_after: timedelta
) -> Any:
    """Leases on a clock that the host's wait to start (its relay's start, then its own wait
    for EC2 capacity) moves on by `host_starts_after`."""

    @contextlib.asynccontextmanager
    async def lease(config: HostConfig, allocation: Allocation) -> AsyncIterator[Any]:
        if config.profile is HostProfile.RUNTIME:
            clock[0] += host_starts_after
        capacity.bind(
            allocation,
            lease_id=f"lease-{allocation.id}",
            token=f"lease-{allocation.id}-0",
            subnet="subnet-a",
            expires_at=EXPIRES,
        )
        capacity.sending(allocation)
        capacity.launched(allocation, f"i-{allocation.id}")
        try:
            yield _TimedLease(config, clock)
        finally:
            capacity.terminated(allocation)

    return lease


async def _no_start(relay_lease: Any, network: HostNetwork, port: int) -> None:
    pass


def test_a_relays_lease_allows_for_its_hosts_later_start() -> None:
    """The relay's clock starts first: by its own start, and by the host's wait for EC2
    capacity (`HostConfig.capacity_wait_s`), which alone can be half an hour."""
    hosts = _hosts(relay_instance=SMALL)
    request = _request(network=LISTED)
    host, relay = hosts.config(request), hosts.relay_config(request)
    assert host.capacity_wait_s == 1800.0
    assert relay.deadline_s - host.deadline_s >= host.capacity_wait_s + 600.0 + 600.0


@pytest.mark.parametrize("wait", [timedelta(0), timedelta(minutes=30), timedelta(minutes=60)])
async def test_a_host_that_starts_late_still_ends_before_its_relay(wait: timedelta) -> None:
    capacity = CapacityRegistry(max_vcpus=8, min_launch_interval_s=0.0)
    clock = [STARTED]
    hosts = _hosts(
        capacity=capacity,
        lease=_timed_leases(capacity, clock, host_starts_after=wait),
        relay_instance=SMALL,
        start_relay=_no_start,
    )
    request = _request(network=LISTED)
    relay_expires = STARTED + timedelta(seconds=hosts.relay_config(request).deadline_s)
    async with hosts.host(request) as host:
        assert host.expires_at == STARTED + wait + timedelta(seconds=request.lifetime_s)
        assert relay_expires - host.expires_at >= timedelta(minutes=10)


async def test_a_host_that_would_outlive_its_relay_is_not_handed_out() -> None:
    """A relay's deadline ends the whole environment, so a host that started too late for its
    relay's lease is refused when it starts, not cut short later."""
    capacity = CapacityRegistry(max_vcpus=8, min_launch_interval_s=0.0)
    clock = [STARTED]
    hosts = _hosts(
        capacity=capacity,
        lease=_timed_leases(capacity, clock, host_starts_after=timedelta(hours=3)),
        relay_instance=SMALL,
        start_relay=_no_start,
    )
    with pytest.raises(LeaseError, match="i-runtime .* its egress relay i-relay only until"):
        async with hosts.host(_request(network=LISTED)):
            raise AssertionError("never reached")
    assert capacity.in_use() == 0


async def test_environments_waiting_for_capacity_do_not_each_hold_a_relay() -> None:
    """With room for one host and its relay, three environments run one after another. Were
    the relay reserved before the host, two of them would hold a relay each, with no room left
    for either's host."""
    capacity = CapacityRegistry(max_vcpus=4, min_launch_interval_s=0.0)
    clock = [STARTED]
    hosts = _hosts(
        capacity=capacity,
        lease=_timed_leases(capacity, clock, host_starts_after=timedelta(0)),
        relay_instance=SMALL,
        start_relay=_no_start,
    )
    served: list[str] = []

    async def environment(name: str) -> None:
        async with hosts.host(_request(network=LISTED)):
            assert capacity.in_use() == 4
            await anyio.sleep(0.05)
            served.append(name)

    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            for name in ("a", "b", "c"):
                group.start_soon(environment, name)
                await anyio.sleep(0.01)
    assert served == ["a", "b", "c"] and capacity.in_use() == 0


async def test_a_host_and_relay_larger_than_the_whole_budget_are_refused_at_once() -> None:
    capacity = CapacityRegistry(max_vcpus=3, min_launch_interval_s=0.0)
    leased: list[str] = []

    @contextlib.asynccontextmanager
    async def lease(config: HostConfig, allocation: Allocation) -> AsyncIterator[Any]:
        leased.append(config.profile.value)
        yield object()

    hosts = _hosts(capacity=capacity, lease=lease, relay_instance=SMALL, start_relay=_no_start)
    with anyio.fail_after(5):
        with pytest.raises(AdmissionError, match="t3.small, m7i.large: 4 vCPUs"):
            async with hosts.host(_request(network=LISTED)):
                raise AssertionError("never reached")
    assert leased == [] and capacity.in_use() == 0


async def test_a_relay_that_does_not_start_leaves_no_host() -> None:
    capacity = CapacityRegistry(max_vcpus=8, min_launch_interval_s=0.0)
    leased: list[str] = []

    @contextlib.asynccontextmanager
    async def lease(config: HostConfig, allocation: Allocation) -> AsyncIterator[Any]:
        leased.append(config.profile.value)
        yield object()

    async def start(relay_lease: Any, network: HostNetwork, port: int) -> None:
        raise LeaseError("the egress relay could not be started")

    hosts = _hosts(capacity=capacity, lease=lease, relay_instance=SMALL, start_relay=start)
    with pytest.raises(LeaseError, match="relay could not be started"):
        async with hosts.host(_request(network=LISTED)):
            raise AssertionError("never reached")
    assert leased == ["relay"] and capacity.in_use() == 0


class _RelayDaemon:
    """The relay host's Docker daemon, as `start_relay` drives it."""

    def __init__(self, *, ready_after: int = 1, fail: str | None = None) -> None:
        self.ready_after, self.fail = ready_after, fail
        self.commands: list[list[str]] = []
        self.probes = 0

    async def check(self, args: list[str], *, timeout_s: float | None = None) -> str:
        self.commands.append(list(args))
        if args[0] == self.fail:
            raise DockerCommandError(["docker", *args], 1, "no such image")
        return ""

    async def run(self, args: list[str], *, timeout_s: float | None = None) -> tuple[int, str, str]:
        if args[0] == "logs":
            return 0, "", "nft: operation not permitted"
        self.probes += 1
        return (0 if self.probes >= self.ready_after else 1), "", ""


class _RelayLease:
    instance_id = "i-relay"

    def __init__(self, daemon: _RelayDaemon, addresses: str = "10.1.2.3 172.17.0.1\n") -> None:
        self.daemon = daemon
        self.addresses = addresses

    async def run(self, command: list[str], *, timeout_s: float = 300.0) -> ExecResult:
        assert command == ["hostname", "-I"]
        return ExecResult(self.addresses, "", 0)

    @contextlib.asynccontextmanager
    async def docker_connection(self) -> AsyncIterator[_RelayDaemon]:
        yield self.daemon


async def test_the_relay_is_the_pinned_image_run_with_the_hosts_allowlist() -> None:
    daemon = _RelayDaemon(ready_after=2)
    await start_relay(cast(Any, _RelayLease(daemon)), LISTED, 4000)
    pull, run = daemon.commands
    assert pull == ["pull", EGRESS_SIDECAR_IMAGE], "by digest, as the sidecars' is"
    assert run[:4] == ["run", "-d", "--name", CONTAINER]
    assert ["--cap-add", "NET_ADMIN"] == run[run.index("--cap-add") :][:2]
    assert ["-p", "4000:4000"] == run[run.index("-p") :][:2] and "--restart" in run
    assert "10.1.2.3:53:53/udp" in run and "10.1.2.3:53:53/tcp" in run, (
        "DNS on the instance's private address, which its own stub resolver doesn't hold"
    )
    script = run[-1]
    assert "\npypi.org:443\n10.9.0.0/16\n" in script and 'addr: ":4000"' in script
    assert "egress-dns-udp" in script, "it answers for the names it carries"
    assert daemon.probes == 2, "returned once the relay said it was ready"


async def test_a_relay_that_cannot_be_pulled_or_is_never_ready_is_a_lease_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(LeaseError, match="could not be started"):
        await start_relay(cast(Any, _RelayLease(_RelayDaemon(fail="pull"))), LISTED)
    from behaviors.rollouts.agents.ec2 import relay as relay_module

    monkeypatch.setattr(relay_module, "_READY_TIMEOUT_S", 0.05)
    with pytest.raises(LeaseError, match="was not ready.*operation not permitted"):
        await start_relay(cast(Any, _RelayLease(_RelayDaemon(ready_after=10**9))), LISTED)
    with pytest.raises(ValueError, match="enforces an allowlist"):
        await start_relay(cast(Any, _RelayLease(_RelayDaemon())), HostNetwork.open())
    with pytest.raises(LeaseError, match="private address"):
        await start_relay(cast(Any, _RelayLease(_RelayDaemon(), addresses="\n")), LISTED)


async def test_a_lease_cant_be_snapshotted() -> None:
    host = Ec2Host(cast(Any, None))
    with pytest.raises(UnsupportedCapabilityError, match="can't be snapshotted"):
        await host.snapshot()


# --- why an instance stopped --------------------------------------------------------------------


def _instance(
    state: str, code: str = "", message: str = "", *, stopped_at: datetime | None = None
) -> dict[str, Any]:
    transition = f"User initiated ({stopped_at:%Y-%m-%d %H:%M:%S} GMT)" if stopped_at else ""
    return {
        "InstanceId": "i-1",
        "State": {"Name": state},
        "StateReason": {"Code": code, "Message": message},
        "StateTransitionReason": transition,
        "Tags": [
            {"Key": names.TAG_EXPIRES_AT, "Value": EXPIRES.isoformat()},
            {"Key": names.TAG_OWNER, "Value": "sweep-7"},
        ],
    }


EARLY = EXPIRES - timedelta(hours=1)


def test_a_running_instance_has_not_stopped() -> None:
    assert classify_stop(_instance("running"), now=EARLY) is None
    assert classify_stop(_instance("pending"), now=EARLY) is None


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("Server.SpotInstanceTermination", StopReason.RECLAIMED),
        ("Client.UserInitiatedShutdown", StopReason.RELEASED),
        ("Client.InstanceInitiatedShutdown", StopReason.GUEST_EXIT),
        ("Server.ScheduledStop", StopReason.HOST_LOST),
        ("Server.InternalError", StopReason.HOST_LOST),
        ("Client.VolumeLimitExceeded", StopReason.UNKNOWN),
    ],
)
def test_a_state_reason_is_translated(code: str, reason: StopReason) -> None:
    stop = classify_stop(_instance("terminated", code, "the provider's words"), now=EARLY)
    assert stop is not None and stop.reason is reason
    assert stop.detail == f"{code}: the provider's words"


@pytest.mark.parametrize(
    "code", ["Client.InstanceInitiatedShutdown", "Client.UserInitiatedShutdown"]
)
def test_a_stop_at_the_leases_deadline_is_its_lifetime(code: str) -> None:
    """The host powers itself off at its deadline, and the janitor terminates what is left: EC2
    reports either as an ordinary shutdown, so the expiry tag is what tells them apart."""
    stop = classify_stop(_instance("terminated", code), now=EXPIRES + timedelta(seconds=5))
    assert stop is not None and stop.reason is StopReason.LIFETIME
    assert "expires-at 2026-11-18T12:00:00+00:00" in stop.detail


def test_a_stop_is_judged_by_when_it_happened_not_when_it_is_asked_about() -> None:
    """A host released an hour before its deadline and looked up long after it is released."""
    stop = classify_stop(
        _instance("terminated", "Client.UserInitiatedShutdown", stopped_at=EARLY),
        now=EXPIRES + timedelta(days=1),
    )
    assert stop is not None and stop.reason is StopReason.RELEASED
    at_deadline = classify_stop(
        _instance("terminated", "Client.UserInitiatedShutdown", stopped_at=EXPIRES),
        now=EXPIRES + timedelta(days=1),
    )
    assert at_deadline is not None and at_deadline.reason is StopReason.LIFETIME


def test_a_reclaimed_instance_is_reclaimed_even_at_its_deadline() -> None:
    stop = classify_stop(
        _instance("terminated", "Server.SpotInstanceTermination"), now=EXPIRES + timedelta(hours=1)
    )
    assert stop is not None and stop.reason is StopReason.RECLAIMED


class _Ec2:
    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self.pages = pages
        self.calls: list[dict[str, Any]] = []
        self.terminated: list[list[str]] = []

    def describe_instances(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return self.pages[len(self.calls) - 1]

    def terminate_instances(self, **kwargs: Any) -> dict[str, Any]:
        self.terminated.append(kwargs["InstanceIds"])
        return {}


class _Session:
    def __init__(self, ec2: _Ec2) -> None:
        self.ec2 = ec2

    def client(self, service: str, **kwargs: Any) -> _Ec2:
        assert service == "ec2"
        return self.ec2


async def test_stop_asks_ec2_about_the_instance() -> None:
    ec2 = _Ec2([{"Reservations": [{"Instances": [_instance("running")]}]}])
    assert await _hosts(session=_Session(ec2)).stop("i-1") is None
    assert ec2.calls == [{"InstanceIds": ["i-1"]}]


async def test_an_expired_lease_comes_out_as_the_host_layers_expiry() -> None:
    capacity = CapacityRegistry(max_vcpus=8, min_launch_interval_s=0.0)

    @contextlib.asynccontextmanager
    async def lease(config: HostConfig, allocation: Allocation) -> AsyncIterator[Any]:
        yield None
        raise LeaseExpired("lease l-1 reached its deadline")

    with pytest.raises(HostExpired, match="l-1 reached its deadline") as caught:
        async with _hosts(capacity=capacity, lease=lease).host(_request()):
            pass
    assert isinstance(caught.value.__cause__, LeaseExpired)
    assert caught.value.kind is AgentRunFailureKind.ENVIRONMENT_EXPIRED
    assert capacity.in_use() == 0
