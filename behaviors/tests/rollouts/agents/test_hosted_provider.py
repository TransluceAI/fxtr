"""The host layer's provider and its snapshot image step, without a compute provider: the
lifetime nesting (host → connection → load → services) with its teardown order, what is refused
before a host exists, and snapshots that are built once and reused."""

import contextlib
import dataclasses
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import pytest

from behaviors.rollouts.agents.containers import (
    ContainerError,
    DockerConnection,
    DockerConnectionLost,
    DockerProvider,
    EgressRelay,
    EnvironmentSpecError,
    LifetimeBoundedProvider,
    PreparedEnvironment,
    ProviderPolicy,
    UnsupportedCapabilityError,
)
from behaviors.rollouts.agents.containers.policy import admit
from behaviors.rollouts.agents.failures import AgentRunFailureKind
from behaviors.rollouts.agents.hosts import (
    HostedDockerProvider,
    HostImage,
    HostNetwork,
    HostRequest,
    HostStop,
    HostStopped,
    InMemorySnapshotIndex,
    NetworkGap,
    SnapshotImages,
    SnapshotRecord,
    StopReason,
)
from behaviors.rollouts.agents.hosts.images import snapshot_key

from .env_specs import compose_spec
from .fake_hosts import FAKE_LIMITS, FakeHosts

pytestmark = pytest.mark.anyio

IMAGE = "alpine@sha256:" + "ab" * 32
ONE = f"services:\n  agent:\n    image: {IMAGE}\n    network_mode: none\n"
WITH_EGRESS = f"services:\n  agent:\n    image: {IMAGE}\n    x-egress: {{allow: [pypi.org]}}\n"
GRANTING = ProviderPolicy(egress_ceiling=frozenset({"pypi.org"}))
DNS = frozenset({NetworkGap.PROVIDER_DNS})
# A provider whose allowlist policy takes names, and matches them exactly.
NAMING_LIMITS = dataclasses.replace(FAKE_LIMITS, domain_gaps=frozenset[NetworkGap]())
# One whose matching of names is as loose as Modal's.
FRONTABLE_LIMITS = dataclasses.replace(
    FAKE_LIMITS, domain_gaps=frozenset({NetworkGap.DOMAIN_FRONTING, NetworkGap.WILDCARD_APEX})
)
BUILD = HostRequest(
    cpus=4, memory_mb=16384, disk_gb=100, lifetime_s=3600.0, network=HostNetwork.open()
)


def _prepared(spec: Any, policy: ProviderPolicy = ProviderPolicy()) -> PreparedEnvironment:
    admitted = admit(spec, policy)
    return PreparedEnvironment(
        spec=spec,
        admitted=admitted,
        platform="linux/amd64",
        images={name: IMAGE for name in spec.compose.services},
        sidecar_image=IMAGE if any(grant.egress for grant in admitted.values()) else None,
    )


@dataclasses.dataclass
class _Images:
    """An image step that boots a fixed image and logs its load."""

    log: list[str]
    policy: ProviderPolicy = ProviderPolicy()
    image: HostImage | None = None

    async def prepare(self, spec: Any) -> PreparedEnvironment:
        self.log.append("prepare")
        return _prepared(spec, self.policy)

    async def boot_image(self, prepared: PreparedEnvironment) -> HostImage | None:
        self.log.append("boot image")
        return self.image

    async def load(self, connection: DockerConnection, prepared: PreparedEnvironment) -> None:
        self.log.append("load")


@pytest.fixture
def inner(monkeypatch: pytest.MonkeyPatch) -> list[tuple[PreparedEnvironment, bool]]:
    """Replaces the inner `DockerProvider`'s environment and prepare; records what it started."""
    started: list[tuple[PreparedEnvironment, bool]] = []

    @contextlib.asynccontextmanager
    async def environment(
        provider: DockerProvider,
        prepared: PreparedEnvironment,
        *,
        may_exit: frozenset[str] = frozenset(),
        remote_teardown: bool = True,
    ) -> AsyncIterator[str]:
        assert provider.connection is not None
        started.append((prepared, remote_teardown))
        yield "environment"

    async def prepare(provider: DockerProvider, spec: Any) -> PreparedEnvironment:
        assert provider.connection is not None
        return _prepared(spec, provider.policy)

    monkeypatch.setattr(DockerProvider, "environment", environment)
    monkeypatch.setattr(DockerProvider, "prepare", prepare)
    return started


def _provider(hosts: FakeHosts, images: Any = None, **options: Any) -> HostedDockerProvider:
    return HostedDockerProvider(
        hosts=hosts,
        images=images if images is not None else _Images(hosts.log),
        cpus=options.pop("cpus", 2),
        memory_mb=options.pop("memory_mb", 8192),
        **options,
    )


# --- the lifetime nesting -----------------------------------------------------------------------


async def test_the_environment_nests_host_connection_load_and_services(
    inner: list[tuple[PreparedEnvironment, bool]],
) -> None:
    hosts = FakeHosts()
    provider = _provider(hosts, _Images(hosts.log, image=HostImage("fake", "snap-1")))
    prepared = _prepared(compose_spec(ONE))
    async with provider.environment(prepared) as environment:
        assert environment == "environment"
        hosts.log.append("body")
    assert hosts.log == [
        "boot image",
        "host host-1 blocked from snap-1",
        "connect host-1",
        "load",
        "body",
        "disconnect host-1",
        "terminate host-1",
    ]
    assert inner == [(prepared, False)], "services started from the record; no remote teardown"
    request = hosts.requests[0]
    assert (request.cpus, request.memory_mb, request.disk_gb) == (2, 8192, 100)
    assert request.lifetime_s == 4 * 3600.0


async def test_a_cancelled_block_still_terminates_the_host(
    inner: list[tuple[PreparedEnvironment, bool]],
) -> None:
    hosts = FakeHosts()
    with anyio.move_on_after(0.1) as scope:
        async with _provider(hosts).environment(_prepared(compose_spec(ONE))):
            await anyio.sleep_forever()
    assert scope.cancelled_caught
    assert hosts.log[-2:] == ["disconnect host-1", "terminate host-1"]


def test_the_provider_bounds_the_environment_by_the_hosts_lifetime_less_its_teardown() -> None:
    provider = _provider(FakeHosts(), lifetime_s=7200.0)
    assert isinstance(provider, LifetimeBoundedProvider)
    assert provider.environment_lifetime_s == 7200.0 - FAKE_LIMITS.teardown_reserve_s


# --- egress -------------------------------------------------------------------------------------


def _egress_spec(*services: str) -> Any:
    """One service per `x-egress` value given (`None` for a service with no network)."""
    lines = ["services:"]
    for index, egress in enumerate(services):
        route = "network_mode: none" if egress == "none" else f"x-egress: {egress}"
        lines += [f"  s{index}:", f"    image: {IMAGE}", f"    {route}"]
        lines += ["    cpus: 0.5", "    mem_limit: 512m"]  # several fit one small host
    return compose_spec("\n".join(lines) + "\n")


async def test_the_host_of_an_environment_with_egress_reaches_only_what_was_granted(
    inner: list[tuple[PreparedEnvironment, bool]],
) -> None:
    """The host's own network is the union of its services' allowlists, so that a process that
    escaped its container reaches no more than the containers could; a host whose environment
    has no egress keeps the provider's network for those."""
    hosts = FakeHosts(limits=NAMING_LIMITS)
    policy = ProviderPolicy(
        egress_ceiling=frozenset({"pypi.org", "*.pythonhosted.org", "10.0.0.0/8", "2001:db8::/32"})
    )
    provider = _provider(hosts, _Images(hosts.log, policy=policy), egress_tolerate=DNS)
    spec = _egress_spec(
        "{allow: [PyPI.org, 10.1.2.3]}",
        "{allow: [files.pythonhosted.org, 10.9.0.0/16, pypi.org, '2001:db8::1']}",
        "none",
    )
    for each in (spec, compose_spec(ONE)):
        async with provider.environment(await provider.prepare(each)):
            pass
    with_egress, without = (request.network for request in hosts.requests)
    assert with_egress == HostNetwork.only(
        "10.1.2.3/32",
        "10.9.0.0/16",
        domains=("files.pythonhosted.org", "pypi.org"),
        tolerate=DNS,
    ), "the union, names folded to lower case, and no IPv6 (the sidecars carry IPv4 only)"
    assert without == HostNetwork.blocked()


async def test_an_unrestricted_grant_needs_an_open_host_and_an_empty_allowlist_no_route(
    inner: list[tuple[PreparedEnvironment, bool]],
) -> None:
    hosts = FakeHosts(limits=NAMING_LIMITS)
    policy = ProviderPolicy(egress_ceiling=frozenset({"pypi.org"}), allow_full=True)
    provider = _provider(hosts, _Images(hosts.log, policy=policy), egress_tolerate=DNS)
    for spec in (_egress_spec("{allow: [pypi.org]}", "full"), _egress_spec("{allow: []}")):
        async with provider.environment(await provider.prepare(spec)):
            pass
    assert [request.network for request in hosts.requests] == [
        HostNetwork.open(),
        HostNetwork.blocked(),
    ]


async def test_a_provider_that_cannot_hold_the_host_to_the_grants_refuses_them() -> None:
    """Nothing is widened to make an environment fit: a provider whose allowlist takes no
    names, or leaves a gap nobody accepted, or that has no allowlist at all, refuses before
    anything is built, and says how to run on an open host instead."""
    spec = compose_spec(WITH_EGRESS)
    cases = [
        (FAKE_LIMITS, DNS, "takes addresses only, not names \\(pypi.org\\)"),
        (NAMING_LIMITS, frozenset[NetworkGap](), "leaves provider_dns reachable"),
        (FRONTABLE_LIMITS, DNS, "leaves domain_fronting reachable"),
        (
            dataclasses.replace(
                FAKE_LIMITS, networks={"open": frozenset(), "blocked": frozenset()}
            ),
            DNS,
            "no allowlist network policy",
        ),
    ]
    for limits, tolerate, problem in cases:
        hosts = FakeHosts(limits=limits)
        provider = _provider(hosts, _Images(hosts.log, policy=GRANTING), egress_tolerate=tolerate)
        with pytest.raises(UnsupportedCapabilityError, match=problem) as refused:
            await provider.prepare(spec)
        assert "egress_network=HostNetwork.open()" in str(refused.value)
        assert hosts.log == []


async def test_a_hosts_relay_reaches_the_sidecars_of_its_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider that holds a host to its allowlist with a relay outside it names the relay on
    the host, and the services' sidecars are started knowing it; a host without one starts
    them as before."""
    relays: list[EgressRelay | None] = []

    @contextlib.asynccontextmanager
    async def environment(
        provider: DockerProvider,
        prepared: PreparedEnvironment,
        *,
        may_exit: frozenset[str] = frozenset(),
        remote_teardown: bool = True,
    ) -> AsyncIterator[str]:
        relays.append(provider.egress_relay)
        yield "environment"

    monkeypatch.setattr(DockerProvider, "environment", environment)
    relay = EgressRelay("203.0.113.7", 4000)
    hosts = FakeHosts(limits=NAMING_LIMITS, egress_relay=relay)
    provider = _provider(hosts, _Images(hosts.log, policy=GRANTING), egress_tolerate=DNS)
    for compose in (WITH_EGRESS, ONE):
        async with provider.environment(await provider.prepare(compose_spec(compose))):
            pass
    assert relays == [relay, None]


async def test_an_operator_can_give_the_host_of_an_environment_with_egress_a_wider_network(
    inner: list[tuple[PreparedEnvironment, bool]],
) -> None:
    hosts = FakeHosts()
    provider = _provider(
        hosts, _Images(hosts.log, policy=GRANTING), egress_network=HostNetwork.open()
    )
    for compose in (WITH_EGRESS, ONE):
        async with provider.environment(await provider.prepare(compose_spec(compose))):
            pass
    assert [request.network.kind for request in hosts.requests] == ["open", "blocked"]


async def test_egress_is_refused_before_anything_is_built_without_a_network_for_it() -> None:
    hosts = FakeHosts()
    spec = compose_spec(WITH_EGRESS)
    none = _provider(hosts, _Images(hosts.log, policy=GRANTING), egress_network=None)
    with pytest.raises(UnsupportedCapabilityError, match="no egress_network"):
        await none.prepare(spec)
    blocked = _provider(
        hosts, _Images(hosts.log, policy=GRANTING), egress_network=HostNetwork.blocked()
    )
    with pytest.raises(UnsupportedCapabilityError, match="blocked network can't carry"):
        await blocked.prepare(spec)
    with pytest.raises(EnvironmentSpecError, match="x-egress"):  # the policy grants none
        await _provider(hosts, egress_network=HostNetwork.open()).prepare(spec)
    assert hosts.log == []


def test_an_egress_grant_is_part_of_what_a_snapshot_was_prepared_from() -> None:
    spec = compose_spec(
        f"services:\n  agent:\n    image: {IMAGE}\n    x-egress: {{allow: [pypi.org]}}\n"
    )
    wider = ProviderPolicy(egress_ceiling=frozenset({"pypi.org"}), allow_full=True)
    narrow = admit(spec, GRANTING)
    assert snapshot_key("fake", spec, narrow, no_new_privileges=True) == snapshot_key(
        "fake", spec, admit(spec, wider), no_new_privileges=True
    ), "the grant is the same under either policy"
    full = compose_spec(f"services:\n  agent:\n    image: {IMAGE}\n    x-egress: full\n")
    assert snapshot_key("fake", full, admit(full, wider), no_new_privileges=True) != snapshot_key(
        "fake", spec, narrow, no_new_privileges=True
    )


# --- refused before a host exists ---------------------------------------------------------------


async def test_a_spec_too_big_for_the_host_is_refused_before_anything_is_built() -> None:
    hosts = FakeHosts()
    with pytest.raises(EnvironmentSpecError, match="doesn't fit a 1-CPU, 2048 MiB host"):
        await _provider(hosts, cpus=1, memory_mb=2048).prepare(compose_spec(ONE))
    assert hosts.log == []


async def test_a_host_beyond_the_providers_limits_is_refused_before_anything_is_built() -> None:
    """A run longer than the provider's cap is an error at prepare, not hours in."""
    hosts = FakeHosts()
    with pytest.raises(UnsupportedCapabilityError, match="over its 86400s cap"):
        await _provider(hosts, lifetime_s=48 * 3600.0).prepare(compose_spec(ONE))
    assert hosts.log == []


async def test_an_environment_prepared_for_another_platform_is_refused_before_a_host() -> None:
    hosts = FakeHosts()
    prepared = dataclasses.replace(_prepared(compose_spec(ONE)), platform="linux/arm64")
    with pytest.raises(ContainerError, match="prepared for linux/arm64"):
        async with _provider(hosts).environment(prepared):
            raise AssertionError("never started")
    assert hosts.log == []


# --- why a host stopped -------------------------------------------------------------------------


async def test_a_lost_connection_is_reported_as_the_hosts_stop_when_it_stopped(
    inner: list[tuple[PreparedEnvironment, bool]],
) -> None:
    hosts = FakeHosts()
    hosts.stops["host-1"] = HostStop(StopReason.RECLAIMED, "Server.SpotInstanceTermination")
    with pytest.raises(HostStopped, match="reclaimed") as raised:
        async with _provider(hosts).environment(_prepared(compose_spec(ONE))):
            raise DockerConnectionLost("host-1", 1, "the tunnel process exited")
    assert raised.value.stop.reason is StopReason.RECLAIMED
    assert isinstance(raised.value.__cause__, DockerConnectionLost)
    assert hosts.log[-3:] == ["disconnect host-1", "stop? host-1", "terminate host-1"]


async def test_a_host_that_hit_its_lifetime_is_an_expired_environment(
    inner: list[tuple[PreparedEnvironment, bool]],
) -> None:
    hosts = FakeHosts()
    hosts.stops["host-1"] = HostStop(StopReason.LIFETIME, "TIMEOUT")
    with pytest.raises(HostStopped) as raised:
        async with _provider(hosts).environment(_prepared(compose_spec(ONE))):
            raise DockerConnectionLost("host-1", 1, "the tunnel process exited")
    assert raised.value.kind is AgentRunFailureKind.ENVIRONMENT_EXPIRED


async def test_a_lost_connection_to_a_running_host_stays_a_lost_connection(
    inner: list[tuple[PreparedEnvironment, bool]],
) -> None:
    hosts = FakeHosts()
    with pytest.raises(DockerConnectionLost):
        async with _provider(hosts).environment(_prepared(compose_spec(ONE))):
            raise DockerConnectionLost("host-1", 1, "the tunnel process exited")


# --- the snapshot image step --------------------------------------------------------------------


async def test_a_spec_is_built_on_a_build_host_and_snapshotted_once(
    inner: list[tuple[PreparedEnvironment, bool]],
) -> None:
    hosts = FakeHosts()
    images = SnapshotImages(hosts, build=BUILD)
    spec = compose_spec(ONE)
    prepared = await images.prepare(spec)
    assert hosts.log == [
        "host host-1 open from base",
        "connect host-1",
        "disconnect host-1",
        "snapshot host-1",
        "terminate host-1",
    ]
    hosts.log.clear()
    assert await images.prepare(spec) == prepared, "the second prepare is the recorded one"
    assert hosts.log == [], "and needs no host"
    image = await images.boot_image(prepared)
    assert image is not None and (image.provider, image.reference) == ("fake", "image-of-host-1")
    assert image.expires_at is not None, "kept for the step's keep_s"
    await images.load(DockerConnection(), prepared)
    assert hosts.log == [], "a host booted from the snapshot has nothing to load"


def _keys(images: SnapshotImages) -> list[str]:
    index = images.index
    assert isinstance(index, InMemorySnapshotIndex)
    return list(index.records)


async def test_runtime_hosts_boot_from_the_snapshot(
    inner: list[tuple[PreparedEnvironment, bool]],
) -> None:
    hosts = FakeHosts()
    provider = _provider(hosts, SnapshotImages(hosts, build=BUILD))
    prepared = await provider.prepare(compose_spec(ONE))
    hosts.log.clear()
    async with provider.environment(prepared):
        pass
    assert hosts.log[0] == "host host-2 blocked from image-of-host-1"


async def test_an_expiring_snapshot_is_prepared_again(
    inner: list[tuple[PreparedEnvironment, bool]],
) -> None:
    hosts = FakeHosts()
    images = SnapshotImages(hosts, build=BUILD)
    spec = compose_spec(ONE)
    prepared = await images.prepare(spec)
    (key,) = _keys(images)
    record = await images.index.get(key)
    assert record is not None
    soon = datetime.now(UTC) + timedelta(minutes=5)
    await images.index.put(
        key, SnapshotRecord(dataclasses.replace(record.image, expires_at=soon), record.manifest)
    )
    with pytest.raises(ContainerError, match="prepare it with this provider"):
        await images.boot_image(prepared)
    hosts.log.clear()
    await images.prepare(spec)
    assert hosts.log[0] == "host host-2 open from base", "built again on a new build host"


async def test_a_change_of_grants_is_a_different_snapshot(
    inner: list[tuple[PreparedEnvironment, bool]],
) -> None:
    hosts = FakeHosts()
    index = InMemorySnapshotIndex()
    spec = compose_spec(ONE)
    await SnapshotImages(hosts, build=BUILD, index=index).prepare(spec)
    await SnapshotImages(
        hosts, build=BUILD, index=index, policy=ProviderPolicy(default_memory_mb=2048)
    ).prepare(spec)
    assert len(index.records) == 2


async def test_an_environment_prepared_elsewhere_has_no_snapshot() -> None:
    images = SnapshotImages(FakeHosts(), build=BUILD)
    with pytest.raises(ContainerError, match="no snapshot holds"):
        await images.boot_image(_prepared(compose_spec(ONE)))


async def test_a_provider_without_snapshots_cannot_use_the_snapshot_path() -> None:
    hosts = FakeHosts(limits=dataclasses.replace(FAKE_LIMITS, snapshots=False))
    with pytest.raises(ContainerError, match="can't be snapshotted"):
        await SnapshotImages(hosts, build=BUILD).prepare(compose_spec(ONE))
    assert hosts.log == []


def test_a_snapshot_record_survives_its_json_form() -> None:
    record = SnapshotRecord(
        HostImage("fake", "im-1", datetime(2027, 1, 1, tzinfo=UTC)), {"version": 1, "images": {}}
    )
    assert SnapshotRecord.from_json(record.to_json()) == record
    kept = SnapshotRecord(HostImage("fake", "im-2"), {"version": 1})
    assert SnapshotRecord.from_json(kept.to_json()) == kept
