"""The EC2 Docker provider without AWS: sizing and admission of specs, and the lifetime nesting
(capacity → lease → connection → pulls → services) with its teardown order, on failure and on
cancellation."""

import contextlib
import hashlib
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import anyio
import pytest

from behaviors.rollouts.agents.containers import (
    ContainerError,
    DockerConnection,
    DockerConnectionLost,
    DockerProvider,
    EgressRelay,
    EnvironmentSpecError,
    PreparedEnvironment,
    ProviderPolicy,
    StoredImage,
    UnsupportedCapabilityError,
)
from behaviors.rollouts.agents.containers.compose_cli import RegistryAuth
from behaviors.rollouts.agents.containers.policy import admit
from behaviors.rollouts.agents.ec2 import hosts as hosts_module
from behaviors.rollouts.agents.ec2 import names
from behaviors.rollouts.agents.ec2 import provider as provider_module
from behaviors.rollouts.agents.ec2.artifacts import Registry
from behaviors.rollouts.agents.ec2.bootstrap import HostProfile
from behaviors.rollouts.agents.ec2.capacity import Allocation, CapacityRegistry, InstanceShape
from behaviors.rollouts.agents.ec2.lease import HostConfig, StackInfo, instance_shape
from behaviors.rollouts.agents.ec2.provider import Ec2DockerProvider, check_fits
from behaviors.rollouts.agents.hosts import HostNetwork, NetworkGap

from .env_specs import compose_spec

pytestmark = pytest.mark.anyio

HOST = "111122223333.dkr.ecr.us-west-2.amazonaws.com"
LARGE = InstanceShape("m7i.large", 2, 8192)
SMALL = InstanceShape("t3.small", 2, 2048)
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


def _reference(artifact: str, byte: str) -> str:
    return f"{HOST}/{names.ARTIFACT_REPOSITORY_PREFIX}/{artifact}@sha256:{byte * 64}"


def _spec(services: str) -> Any:
    return compose_spec("services:\n" + services)


ONE = "  agent:\n    image: alpine@sha256:" + "ab" * 32 + "\n    network_mode: none\n"
TWO = ONE + "  db:\n    image: alpine@sha256:" + "ab" * 32 + "\n    network_mode: none\n"
SMALL_TWO = TWO.replace(
    "network_mode: none\n", "network_mode: none\n    cpus: 1\n    mem_limit: 2g\n"
)


def _config_of(reference: str) -> str:
    return "sha256:" + hashlib.sha256(f"config of {reference}".encode()).hexdigest()


def _stored(reference: str) -> StoredImage:
    return StoredImage(
        reference.partition("@")[0],
        reference.partition("@")[0].rpartition("/")[2],
        reference.partition("@")[2],
        _config_of(reference),
    )


def _prepared(
    spec: Any,
    images: dict[str, str],
    *,
    policy: ProviderPolicy = ProviderPolicy(),
    sidecar: str | None = None,
) -> PreparedEnvironment:
    """Each service's image (and the sidecar's) as a stored copy in the repository its reference
    names."""
    return PreparedEnvironment(
        spec=spec,
        admitted=admit(spec, policy),
        platform="linux/amd64",
        images=images,
        sidecar_image=sidecar,
        stored={name: _stored(reference) for name, reference in images.items()},
        stored_sidecar=_stored(sidecar) if sidecar is not None else None,
    )


# --- sizing and admission ------------------------------------------------------------------------


def test_one_service_with_default_limits_fits_a_large_host() -> None:
    check_fits(admit(_spec(ONE), ProviderPolicy()), LARGE, 1024)


def test_services_without_limits_are_sized_by_the_policy_defaults() -> None:
    """Two services that declare nothing still get 2 CPUs and 4 GiB each from the policy."""
    with pytest.raises(EnvironmentSpecError, match="policy's defaults") as excinfo:
        check_fits(admit(_spec(TWO), ProviderPolicy()), LARGE, 1024)
    assert "CPU limits total 4" in str(excinfo.value)
    assert "memory limits total 8192 MiB" in str(excinfo.value)


def test_declared_limits_are_what_is_sized() -> None:
    check_fits(admit(_spec(SMALL_TWO), ProviderPolicy()), LARGE, 1024)


def test_the_host_reserve_counts_against_memory() -> None:
    big = ONE.replace("network_mode: none\n", "network_mode: none\n    mem_limit: 7680m\n")
    with pytest.raises(EnvironmentSpecError, match="reserve"):
        check_fits(admit(_spec(big), ProviderPolicy()), LARGE, 1024)


class _Images:
    """Stands in for the `ImageCoordinator`: its policy, its registry, and prepare."""

    def __init__(self) -> None:
        self.policy = ProviderPolicy()
        self.registry = Registry(cast(Any, None), STACK, "us-west-2", "push-role", "pull-role")
        self.prepared: list[Any] = []

    async def prepare(self, spec: Any) -> PreparedEnvironment:
        self.prepared.append(spec)
        return _prepared(spec, {name: _reference("a1", "1") for name in spec.compose.services})


def _provider(images: _Images | None = None, **options: Any) -> Ec2DockerProvider:
    return Ec2DockerProvider(
        session=cast(Any, None),
        stack=STACK,
        images=cast(Any, images or _Images()),
        capacity=options.pop("capacity", CapacityRegistry(max_vcpus=8, min_launch_interval_s=0.0)),
        instance=LARGE,
        image_id="ami-1",
        **{"pull_retry_delay_s": 0.0, **options},
    )


async def test_a_spec_too_big_for_the_host_is_refused_before_anything_is_built() -> None:
    images = _Images()
    with pytest.raises(EnvironmentSpecError, match="doesn't fit"):
        await _provider(images).prepare(_spec(TWO))
    assert images.prepared == []


async def test_images_from_elsewhere_are_refused_before_leasing() -> None:
    prepared = _prepared(_spec(ONE), {"agent": "alpine@sha256:" + "ab" * 32})
    with pytest.raises(ContainerError, match="not one of this installation's artifacts"):
        async with _provider().environment(prepared):
            raise AssertionError("never started")


# --- the lifetime nesting -----------------------------------------------------------------------


class _World:
    """Fakes for everything `environment()` nests, logging each step in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.log: list[str] = []
        self.pulls: list[str] = []
        self.pull_auth: list[list[str]] = []
        self.block_pull = False
        self.pull_fails = 0
        self.pull_stderr = "toomanyrequests"
        self.pull_raises: list[Exception] = []
        self.reservations: list[Allocation] = []
        self.inner: list[tuple[PreparedEnvironment, bool]] = []
        self.relays: list[EgressRelay | None] = []  # what each started environment was given
        # The image ID the daemon reports for a reference, where it isn't its recorded config.
        self.ids: dict[str, str] = {}
        world = self

        class _Lease:
            instance_id = "i-1"

            def __init__(self, config: HostConfig) -> None:
                self.address = (
                    "203.0.113.7" if config.profile is HostProfile.RELAY else "198.51.100.9"
                )
                self.expires_at = datetime.now(UTC) + timedelta(seconds=config.deadline_s)

            async def allow_ingress(self, cidr: str, port: int, protocol: str = "tcp") -> None:
                world.log.append(f"relay lets {cidr} reach {port}/{protocol}")

            @contextlib.asynccontextmanager
            async def docker_connection(self) -> AsyncIterator[DockerConnection]:
                world.log.append("connect")
                try:
                    yield DockerConnection()
                finally:
                    world.log.append("disconnect")

        @contextlib.asynccontextmanager
        async def lease(
            provider: Ec2DockerProvider, config: HostConfig, allocation: Allocation
        ) -> AsyncIterator[Any]:
            world.log.append(f"lease {config.profile.value} {config.deadline_s:g}")
            world.reservations.append(allocation)
            registry = provider.capacity
            registry.bind(
                allocation,
                lease_id="lease-1",
                token="lease-1-0",
                subnet="subnet-a",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
            registry.sending(allocation)
            registry.launched(allocation, "i-1")
            try:
                yield _Lease(config)
            finally:
                registry.terminated(allocation)
                world.log.append("terminate")

        async def run(
            connection: object,
            args: Sequence[str],
            *,
            cwd: Path | None = None,
            timeout_s: float | None = None,
            extra_env: object = None,
            registry_auth: RegistryAuth | None = None,
        ) -> tuple[int, str, str]:
            if args[0] == "pull":
                assert registry_auth is not None and registry_auth.password == "token"
                world.pulls.append(args[-1])
                if world.block_pull:
                    await anyio.sleep_forever()
                if world.pull_raises:
                    raise world.pull_raises.pop(0)
                if world.pull_fails:
                    world.pull_fails -= 1
                    return 1, "", world.pull_stderr
                return 0, "", ""
            if args[:3] == ["image", "inspect", "--format"]:
                ids = [world.ids.get(r, _config_of(r)) for r in args[4:]]
                return 0, "".join(f"{i}\n" for i in ids), ""
            if args[:2] == ["image", "inspect"]:
                return 1, "", "no such image"
            raise AssertionError(f"unexpected docker call {list(args)}")

        async def pull_auth(
            registry: Registry, repositories: Sequence[str]
        ) -> dict[str, RegistryAuth]:
            world.pull_auth.append(list(repositories))
            return {repository: RegistryAuth(HOST, "AWS", "token") for repository in repositories}

        @contextlib.asynccontextmanager
        async def inner(
            provider: DockerProvider,
            prepared: PreparedEnvironment,
            *,
            may_exit: frozenset[str] = frozenset(),
            remote_teardown: bool = True,
        ) -> AsyncIterator[str]:
            assert provider.connection is not None
            world.inner.append((prepared, remote_teardown))
            world.relays.append(provider.egress_relay)
            world.log.append("start")
            try:
                yield "environment"
            finally:
                world.log.append("stop")

        monkeypatch.setattr(Ec2DockerProvider, "_lease", lease)
        monkeypatch.setattr(DockerConnection, "run", run)
        monkeypatch.setattr(Registry, "pull_auth", pull_auth)
        monkeypatch.setattr(DockerProvider, "environment", inner)


async def test_the_environment_nests_capacity_lease_connection_pulls_and_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch)
    capacity = CapacityRegistry(max_vcpus=8, min_launch_interval_s=0.0)
    provider = _provider(capacity=capacity, lease_duration_s=7200.0)
    a, b = _reference("a1", "1"), _reference("b2", "2")
    prepared = _prepared(_spec(SMALL_TWO), {"agent": a, "db": b})
    async with provider.environment(prepared) as environment:
        assert environment == "environment"
        assert capacity.in_use() == 2, "the host is charged while it runs"
        world.log.append("body")
    assert world.log == [
        "lease runtime 7200",
        "connect",
        "start",
        "body",
        "stop",
        "disconnect",
        "terminate",
    ]
    assert world.pull_auth == [
        [f"{names.ARTIFACT_REPOSITORY_PREFIX}/a1", f"{names.ARTIFACT_REPOSITORY_PREFIX}/b2"]
    ], "one token, for exactly the environment's repositories"
    assert world.pulls == sorted([a, b])
    assert world.inner == [(prepared, False)], (
        "services started from the record; no remote teardown"
    )
    assert capacity.in_use() == 0


async def test_an_environment_with_an_allowlist_runs_behind_a_relay_leased_beside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host layer asks for a host held to the services' allowlists; EC2 serves it with a
    relay on an instance of its own, started with the union of the lists before the runtime
    host exists, and the services' sidecars are started knowing where it is."""
    world = _World(monkeypatch)
    started: list[tuple[HostNetwork, int]] = []

    async def start(lease: object, network: HostNetwork, port: int) -> None:
        started.append((network, port))
        world.log.append("relay started")

    monkeypatch.setattr(hosts_module, "start_relay", start)
    spec = _spec(ONE.replace("network_mode: none", "x-egress: {allow: [pypi.org, 10.1.2.3]}"))
    policy = ProviderPolicy(egress_ceiling=frozenset({"pypi.org", "10.0.0.0/8"}))
    agent, sidecar = _reference("a1", "1"), _reference("s9", "9")
    prepared = _prepared(spec, {"agent": agent}, policy=policy, sidecar=sidecar)
    images = _Images()
    images.policy = policy
    capacity = CapacityRegistry(max_vcpus=8, min_launch_interval_s=0.0)
    provider = _provider(images, capacity=capacity, relay_instance=SMALL)
    async with provider.environment(prepared):
        assert capacity.in_use() == 4, "the runtime host and its relay"
    ((network, port),) = started
    assert (network.cidrs, network.domains) == (("10.1.2.3/32",), ("pypi.org",))
    assert network.tolerate == frozenset(
        {NetworkGap.PROVIDER_REGISTRY, NetworkGap.DOMAIN_FRONTING}
    ), "what EC2's allowlist leaves wider, accepted by name"
    assert world.log[:6] == [
        "lease relay 19200",
        "relay started",
        "lease runtime 14400",
        f"relay lets 198.51.100.9/32 reach {port}/tcp",
        "relay lets 198.51.100.9/32 reach 53/tcp",
        "relay lets 198.51.100.9/32 reach 53/udp",
    ]
    assert world.log[-2:] == ["terminate", "terminate"] and capacity.in_use() == 0
    assert world.relays == [EgressRelay("203.0.113.7", port, resolves=True)]
    assert world.pulls == sorted([agent, sidecar]), "the sidecar still comes from ECR"


async def test_an_environment_with_an_allowlist_is_refused_without_a_relay_or_an_open_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a relay instance type, EC2 can't hold a host to an allowlist from outside, so
    nothing with one runs there unless an open host is asked for; an unrestricted grant already
    says the host is open."""
    world = _World(monkeypatch)
    spec = _spec(ONE.replace("network_mode: none", "x-egress: {allow: [pypi.org, 10.1.2.3]}"))
    policy = ProviderPolicy(egress_ceiling=frozenset({"pypi.org", "10.0.0.0/8"}), allow_full=True)
    prepared = _prepared(
        spec, {"agent": _reference("a1", "1")}, policy=policy, sidecar=_reference("s9", "9")
    )
    images = _Images()
    images.policy = policy
    with pytest.raises(UnsupportedCapabilityError, match="no allowlist network policy") as refused:
        async with _provider(images).environment(prepared):
            raise AssertionError("never reached")
    assert "egress_network=HostNetwork.open()" in str(refused.value)
    assert world.log == [], "refused before a host is leased"
    full = _spec(ONE.replace("network_mode: none", "x-egress: full"))
    unrestricted = _prepared(
        full, {"agent": _reference("a1", "1")}, policy=policy, sidecar=_reference("s9", "9")
    )
    async with _provider(images).environment(unrestricted):
        pass
    assert world.log[0] == "lease build 14400"


async def test_an_environment_with_egress_runs_in_the_build_network_with_its_sidecar_pulled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch)
    spec = _spec(ONE.replace("network_mode: none", "x-egress: {allow: [pypi.org]}"))
    policy = ProviderPolicy(egress_ceiling=frozenset({"pypi.org"}))
    agent, sidecar = _reference("a1", "1"), _reference("s9", "9")
    prepared = _prepared(spec, {"agent": agent}, policy=policy, sidecar=sidecar)
    images = _Images()
    images.policy = policy
    async with _provider(images, egress_network=HostNetwork.open()).environment(prepared):
        pass
    assert world.log[0] == "lease build 14400", "a runtime host reaches only the registry"
    assert world.pulls == sorted([agent, sidecar]), "the sidecar comes from ECR like the rest"
    world.ids[sidecar] = "sha256:" + "f" * 64
    with pytest.raises(ContainerError, match="aren't their recorded config digests"):
        async with _provider(images, egress_network=HostNetwork.open()).environment(prepared):
            raise AssertionError("never reached")
    with pytest.raises(UnsupportedCapabilityError, match="no egress_network"):
        async with _provider(images, egress_network=None).environment(prepared):
            raise AssertionError("never reached")


async def test_an_image_whose_id_isnt_its_recorded_config_never_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch)
    reference = _reference("a1", "1")
    world.ids[reference] = "sha256:" + "f" * 64
    prepared = _prepared(_spec(ONE), {"agent": reference})
    with pytest.raises(ContainerError, match="aren't their recorded config digests"):
        async with _provider().environment(prepared):
            raise AssertionError("never reached")
    assert world.inner == [], "nothing started"
    assert world.log == ["lease runtime 14400", "connect", "disconnect", "terminate"]


async def test_a_cancellation_mid_pull_terminates_the_host_and_frees_its_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch)
    world.block_pull = True
    capacity = CapacityRegistry(max_vcpus=8, min_launch_interval_s=0.0)
    prepared = _prepared(_spec(ONE), {"agent": _reference("a1", "1")})
    with anyio.move_on_after(0.2) as scope:
        async with _provider(capacity=capacity).environment(prepared):
            raise AssertionError("never reached")
    assert scope.cancelled_caught
    assert world.log == ["lease runtime 14400", "connect", "disconnect", "terminate"]
    assert world.inner == [], "nothing started"
    assert capacity.in_use() == 0


async def test_a_failed_pull_is_retried_once_then_fails_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch)
    prepared = _prepared(_spec(ONE), {"agent": _reference("a1", "1")})
    world.pull_fails = 1
    async with _provider().environment(prepared):
        pass
    assert len(world.pulls) == 2
    world.pulls.clear()
    world.log.clear()
    world.pull_fails = 2
    with pytest.raises(ContainerError, match="toomanyrequests"):
        async with _provider().environment(prepared):
            raise AssertionError("never reached")
    assert len(world.pulls) == 2
    assert world.log[-2:] == ["disconnect", "terminate"]


async def test_a_failed_pull_names_its_cause_without_presigned_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch)
    prepared = _prepared(_spec(ONE), {"agent": _reference("a1", "1")})
    world.pull_fails = 2
    url = "https://prod-us-west-2-starport-layer-bucket.s3.us-west-2.amazonaws.com/3c16/53f4"
    query = (
        "?rid=2ed0&X-Amz-Security-Token=" + "IQoJb3JpZ2luX2VjEBE" * 100 + "&X-Amz-Signature=6758"
    )
    world.pull_stderr = (
        f'failed to copy: httpReadSeeker: failed open: failed to do request: Get "{url}{query}": '
        "dial tcp 52.92.1.1:443: i/o timeout"
    )
    with pytest.raises(ContainerError) as raised:
        async with _provider().environment(prepared):
            raise AssertionError("never reached")
    message = str(raised.value)
    assert "X-Amz-Security-Token" not in message and "IQoJ" not in message
    assert f'Get "{url}?<query redacted>": dial tcp 52.92.1.1:443: i/o timeout' in message


async def test_a_failed_pull_waits_before_its_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    prepared = _prepared(_spec(ONE), {"agent": _reference("a1", "1")})
    world.pull_fails = 1
    sleeps: list[float] = []
    real_sleep = anyio.sleep

    async def sleep(delay: float) -> None:
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(provider_module.anyio, "sleep", sleep)
    async with _provider(pull_retry_delay_s=7.0).environment(prepared):
        pass
    assert len(world.pulls) == 2 and 7.0 in sleeps


async def test_sizing_is_refused_before_waiting_for_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch)
    capacity = CapacityRegistry(max_vcpus=2, min_launch_interval_s=0.0)
    prepared = _prepared(_spec(TWO), {"agent": _reference("a1", "1"), "db": _reference("a1", "1")})
    async with capacity.hold(LARGE):  # full: a wait would hang
        with anyio.fail_after(1):
            with pytest.raises(EnvironmentSpecError, match="doesn't fit"):
                async with _provider(capacity=capacity).environment(prepared):
                    raise AssertionError("never reached")
    assert world.log == []


@pytest.mark.parametrize(
    "failure",
    [TimeoutError("docker pull exceeded 900s"), DockerConnectionLost("ssh", 1, "tunnel died")],
    ids=["timeout", "connection-lost"],
)
async def test_a_pull_that_times_out_or_loses_the_connection_is_retried(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    world = _World(monkeypatch)
    prepared = _prepared(_spec(ONE), {"agent": _reference("a1", "1")})
    world.pull_raises = [failure]
    async with _provider().environment(prepared):
        pass
    assert len(world.pulls) == 2
    world.pulls.clear()
    world.pull_raises = [failure, failure]
    with pytest.raises(ContainerError, match=type(failure).__name__):
        async with _provider().environment(prepared):
            raise AssertionError("never reached")
    assert len(world.pulls) == 2, "bounded"


async def test_an_environment_prepared_for_another_platform_is_refused_before_leasing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch)
    prepared = PreparedEnvironment(
        spec=_spec(ONE),
        admitted=admit(_spec(ONE), ProviderPolicy()),
        platform="linux/arm64",
        images={"agent": _reference("a1", "1")},
    )
    with pytest.raises(ContainerError, match="prepared for linux/arm64"):
        async with _provider().environment(prepared):
            raise AssertionError("never started")
    assert world.log == []


@pytest.mark.parametrize(
    ("architectures", "platform"),
    [(["i386", "x86_64"], "linux/amd64"), (["arm64"], "linux/arm64")],
)
async def test_an_instance_types_platform_comes_from_its_architecture(
    architectures: list[str], platform: str
) -> None:
    class _Ec2:
        def describe_instance_types(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "InstanceTypes": [
                    {
                        "VCpuInfo": {"DefaultVCpus": 2},
                        "MemoryInfo": {"SizeInMiB": 8192},
                        "ProcessorInfo": {"SupportedArchitectures": architectures},
                    }
                ]
            }

    class _Session:
        def client(self, service: str) -> _Ec2:
            return _Ec2()

    shape = await instance_shape(cast(Any, _Session()), "x.large")
    assert shape == InstanceShape("x.large", 2, 8192, platform)
