"""Docker on leased EC2 hosts: one `RUNTIME` lease per environment, never reused.

`Ec2DockerProvider` is the host layer's provider (`hosts.provider.HostedDockerProvider`) over
EC2's hosts (`hosts.Ec2Hosts`) and its image step, `EcrImages`. `prepare` resolves a spec to ECR
digests through the `ImageCoordinator` (building on a build lease if needed).
`environment(prepared)` is the layer's one nesting, all in the caller's task: an allocation from
the driver's capacity registry, a runtime lease, a Docker connection to the lease's daemon, a
pull of every image by digest with a token that can read only those repositories (each pulled
image's ID checked against its recorded config digest), and the services started by an inner
`DockerProvider` from the prepared record.

The lease bounds the environment's lifetime: shortly before it expires the caller's block is
cancelled, the host terminated, and `HostExpired` (an `EnvironmentExpired`) raised. Preparation
and the wait for capacity happen before the lease starts, so they never use up its lifetime;
provisioning, pulls and startup do.

Teardown is the host's termination, which removes every container, network and volume (the root
volume is deleted with the instance); the inner provider removes only the driver's local
workspace. What is reachable from a runtime host is the registry and nothing else.

An environment in which the policy granted a service egress runs on a runtime host too, with a
relay beside it. The host layer asks for a host held to what the services' allowlists name
(`hosts/egress.py`), and `Ec2Hosts` serves that with a second, small instance leased for the
environment alone, running the egress relay with that allowlist (`relay.py`): the runtime host's
security group lets it reach the registry and that relay's port and nothing else, and each
service's sidecar sends what it lets through to the relay. A process that escaped its container
is on a host whose only other route is the same relay. The sidecar's image comes from ECR like
the rest. Without a relay instance type (`relay_instance=None`), such an environment is refused
at `prepare`.

`egress_network=HostNetwork.open()` leases the host in the build network instead, with open
egress and no relay: each service still reaches only its allowlist through its sidecar, but
nothing holds a process that escaped its container. An unrestricted grant (`x-egress: full`)
compiles to an open host and runs there without being asked for.

The provider is also the installation's `Retention`: `pin`, `release` and `get` are `pins.Pins`'
(`hosts/retention.py` has the rules), checked against an installation new enough for pins.
"""

import re
from collections.abc import Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

import anyio

from behaviors.rollouts.agents.containers.compose_cli import DockerConnection, RegistryAuth
from behaviors.rollouts.agents.containers.docker import DockerEnvironment
from behaviors.rollouts.agents.containers.errors import ContainerError, DockerConnectionLost
from behaviors.rollouts.agents.containers.policy import AdmittedService, ProviderPolicy
from behaviors.rollouts.agents.containers.prepared import STORED_SIDECAR, PreparedEnvironment
from behaviors.rollouts.agents.containers.spec import EnvironmentSpec
from behaviors.rollouts.agents.driver_watch import DEFAULT_DRIVER_TIMEOUT_S
from behaviors.rollouts.agents.ec2 import aws, deploy, names
from behaviors.rollouts.agents.ec2.ami import latest_host_image
from behaviors.rollouts.agents.ec2.bootstrap import HostProfile
from behaviors.rollouts.agents.ec2.capacity import Allocation, CapacityRegistry, InstanceShape
from behaviors.rollouts.agents.ec2.coordinator import ImageCoordinator, coordinator
from behaviors.rollouts.agents.ec2.hosts import RELAY_DOMAIN_GAPS, RUNTIME_GAPS, Ec2Hosts
from behaviors.rollouts.agents.ec2.lease import (
    TEARDOWN_RESERVE_S,
    Ec2HostLease,
    HostConfig,
    LeaseError,
    StackInfo,
    check_installation,
    ec2_inspector,
    instance_shape,
    lease_host,
)
from behaviors.rollouts.agents.ec2.pins import Pins
from behaviors.rollouts.agents.hosts import admission
from behaviors.rollouts.agents.hosts.interfaces import HostImage, HostNetwork
from behaviors.rollouts.agents.hosts.provider import HostedDockerProvider
from behaviors.rollouts.agents.hosts.retention import Pin

if TYPE_CHECKING:
    import boto3

# What the host's own processes (the Docker daemon, sshd, the kernel) keep beyond the services'
# memory limits.
DEFAULT_MEMORY_RESERVE_MB = 1024
DEFAULT_LEASE_DURATION_S = 4 * 3600.0


@dataclass(frozen=True)
class Ec2DockerProvider:
    """A `ContainerProvider` running each environment on its own EC2 runtime host.

    Attributes:
        session: Acts as the installation's driver role.
        stack: The installation.
        images: Prepares specs into ECR; its policy is this provider's.
        capacity: The driver's host budget, shared with the coordinator's build hosts.
        instance: The runtime hosts' instance type and size.
        image_id: The runtime hosts' machine image.
        lease_duration_s: Each environment's lifetime, from its lease's start (after the wait for
            capacity); the run is cancelled shortly before it ends. An operational bound, also
            on what a host the driver loses track of can cost.
        memory_reserve_mb: Memory kept for the host itself, beyond the services' limits.
        pull_timeout_s: Budget for pulling one image.
        pull_retry_delay_s: Pause before a failed pull's retry, so that a transient cause (a
            resolver's cache, a dropped connection) has time to clear.
        start_timeout_s: The inner provider's startup budget.
        listener_port: The in-container proxy listener's port.
        egress_network: The network of a host whose environment has a service with egress.
            `"allowlists"` (the default) is what the services' allowlists name, enforced by a
            relay on an instance of its own (`relay_instance`). `HostNetwork.open()` leases the
            host in the build network, where only the sidecars narrow each service to its
            allowlist. None refuses every environment with egress.
        relay_instance: The instance type of each such host's egress relay, and its size,
            charged to `capacity` beside the host. None offers no relay, and an environment
            with an allowlist is then refused unless `egress_network` is an open network.
        relay_image_id: The relay's machine image (default: `image_id`).
        owner: Recorded on every lease.
        driver_timeout_s: How long a runtime host outlives a driver it has stopped hearing from
            (`HostRequest.driver_timeout_s`); None leaves it to its lease.
    """

    session: "boto3.Session"
    stack: StackInfo
    images: ImageCoordinator
    capacity: CapacityRegistry
    instance: InstanceShape
    image_id: str
    lease_duration_s: float = DEFAULT_LEASE_DURATION_S
    memory_reserve_mb: int = DEFAULT_MEMORY_RESERVE_MB
    pull_timeout_s: float = 900.0
    pull_retry_delay_s: float = 10.0
    start_timeout_s: float = 300.0
    listener_port: int = 8971
    root_volume_gb: int = 100
    egress_network: HostNetwork | Literal["allowlists"] | None = "allowlists"
    relay_instance: InstanceShape | None = None
    relay_image_id: str | None = None
    owner: str = "behaviors"
    driver_timeout_s: float | None = DEFAULT_DRIVER_TIMEOUT_S

    @property
    def environment_lifetime_s(self) -> float:
        """The lease's duration, less the reserve its teardown starts in."""
        return self.lease_duration_s - TEARDOWN_RESERVE_S

    @property
    def hosted(self) -> HostedDockerProvider:
        """This provider in the host layer's terms: runtime hosts of `instance`, cut off from
        everything but the registry, with their images pulled from ECR. The host of an
        environment with egress also reaches its relay, or, when `egress_network` is an open
        network, is leased in the build network instead."""
        return HostedDockerProvider(
            hosts=Ec2Hosts(
                session=self.session,
                stack=self.stack,
                capacity=self.capacity,
                instance=self.instance,
                image_id=self.image_id,
                lease=self._lease,
                relay_instance=self.relay_instance,
                relay_image_id=self.relay_image_id,
            ),
            images=EcrImages(
                self.images,
                pull_timeout_s=self.pull_timeout_s,
                pull_retry_delay_s=self.pull_retry_delay_s,
            ),
            cpus=self.instance.vcpus,
            memory_mb=self.instance.memory_mb,
            disk_gb=self.root_volume_gb,
            lifetime_s=self.lease_duration_s,
            network=HostNetwork.blocked(tolerate=RUNTIME_GAPS),
            egress_network=self.egress_network,
            egress_tolerate=RUNTIME_GAPS | RELAY_DOMAIN_GAPS,
            memory_reserve_mb=self.memory_reserve_mb,
            start_timeout_s=self.start_timeout_s,
            listener_port=self.listener_port,
            owner=self.owner,
            host_name=f"a {self.instance.instance_type}",
            driver_timeout_s=self.driver_timeout_s,
        )

    async def prepare(self, spec: EnvironmentSpec) -> PreparedEnvironment:
        """Admission and sizing first (a spec that can't run here builds nothing), then the
        coordinator's ECR artifacts."""
        return await self.hosted.prepare(spec)

    def environment(
        self, prepared: PreparedEnvironment, *, may_exit: frozenset[str] = frozenset()
    ) -> AbstractAsyncContextManager[DockerEnvironment]:
        return self.hosted.environment(prepared, may_exit=may_exit)

    async def pin(
        self,
        target: PreparedEnvironment | Collection[str],
        *,
        purpose: str,
        owner: str | None = None,
        expires_at: datetime | None = None,
    ) -> Pin:
        """Keep `target`'s artifacts from reclamation until `expires_at` (None: until released);
        see `pins.Pins.pin`. One pin per prepared environment; a sweep keeps its pin ids."""
        await check_installation(
            self.session, self.stack, HostProfile.BUILD, minimum_version=names.PINS_VERSION
        )
        return await Pins(self.images.records).pin(
            target, purpose=purpose, expires_at=expires_at, owner=owner or self.owner
        )

    async def release(self, pin_id: str) -> bool:
        return await Pins(self.images.records).release(pin_id)

    async def get(self, pin_id: str) -> Pin | None:
        return await Pins(self.images.records).get(pin_id)

    async def pinned(self, pin_id: str) -> PreparedEnvironment:
        """The exact prepared environment an active pin holds, to run again."""
        return await Pins(self.images.records).load(pin_id)

    def _lease(
        self, config: HostConfig, allocation: Allocation
    ) -> AbstractAsyncContextManager[Ec2HostLease]:
        return lease_host(self.session, self.stack, config, allocation=allocation)


@dataclass(frozen=True)
class EcrImages:
    """EC2's image step: the registry path. Images are built and kept in ECR by the
    `ImageCoordinator`, a runtime host boots the installation's base image, and every image is
    then pulled onto it by digest, with a token that can read only this environment's
    repositories.

    Attributes:
        coordinator: Prepares specs into ECR; its policy is the step's.
        pull_timeout_s: Budget for pulling one image.
        pull_retry_delay_s: Pause before a failed pull's retry, so that a transient cause (a
            resolver's cache, a dropped connection) has time to clear.
    """

    coordinator: ImageCoordinator
    pull_timeout_s: float = 900.0
    pull_retry_delay_s: float = 10.0

    @property
    def policy(self) -> ProviderPolicy:
        return self.coordinator.policy

    async def prepare(self, spec: EnvironmentSpec) -> PreparedEnvironment:
        return await self.coordinator.prepare(spec)

    async def boot_image(self, prepared: PreparedEnvironment) -> HostImage | None:
        """None: the base image. Refuses images that aren't this installation's artifacts, so
        that happens before a host is leased."""
        _repositories(_references(prepared), self.coordinator.registry.host)
        return None

    async def load(self, connection: DockerConnection, prepared: PreparedEnvironment) -> None:
        references = _references(prepared)
        repositories = _repositories(references, self.coordinator.registry.host)
        auth = await self.coordinator.registry.pull_auth(repositories)
        await pull_all(
            connection,
            references,
            auth,
            timeout_s=self.pull_timeout_s,
            retry_delay_s=self.pull_retry_delay_s,
        )
        await check_image_ids(connection, prepared)


def check_fits(
    admitted: Mapping[str, AdmittedService], instance: InstanceShape, memory_reserve_mb: int
) -> None:
    """Refuse an environment whose services' limits (as admitted, defaults included) don't fit
    the instance (`hosts.admission.check_fits`)."""
    admission.check_fits(
        admitted,
        cpus=instance.vcpus,
        memory_mb=instance.memory_mb,
        memory_reserve_mb=memory_reserve_mb,
        host=f"a {instance.instance_type}",
    )


def _by_name(prepared: PreparedEnvironment) -> dict[str, str]:
    """The reference of every image the environment runs, by the name its stored copy goes by:
    each service's, and the egress sidecar's as `STORED_SIDECAR`."""
    if not prepared.stored:
        raise ContainerError(
            "this environment's images aren't stored artifacts; prepare it with this provider"
        )
    references = dict(prepared.images)
    if prepared.sidecar_image is not None:
        references[STORED_SIDECAR] = prepared.sidecar_image
    return references


def _references(prepared: PreparedEnvironment) -> list[str]:
    return sorted(set(_by_name(prepared).values()))


async def check_image_ids(connection: DockerConnection, prepared: PreparedEnvironment) -> None:
    """Every image the environment runs (the sidecar's included), as the daemon now has it, must
    have its recorded config digest as its ID (the classic image store's ID). The daemon checked
    each pull against its manifest digest; this ties what runs to the record's config as well."""
    references = _by_name(prepared)
    stored = prepared.stored_by_name()
    names_ = sorted(references)
    exit_code, stdout, stderr = await connection.run(
        ["image", "inspect", "--format", "{{.Id}}", *(references[n] for n in names_)],
        timeout_s=60.0,
    )
    ids = stdout.split() if exit_code == 0 else []
    expected = [stored[n].config_digest for n in names_]
    if ids != expected:
        raise ContainerError(
            "the pulled images' IDs aren't their recorded config digests: expected "
            f"{dict(zip(names_, expected, strict=True))}, the daemon reports "
            f"{(stdout or stderr).strip()[-2000:]}"
        )


def _repository_of(reference: str) -> str:
    """`host/repository@digest` → `repository`."""
    return reference.partition("@")[0].partition("/")[2]


def _repositories(references: Sequence[str], registry: str) -> list[str]:
    """The ECR repositories behind `references`; each must be this installation's artifact."""
    repositories: set[str] = set()
    for reference in references:
        host = reference.partition("/")[0]
        repository = _repository_of(reference)
        if host != registry or not repository.startswith(names.ARTIFACT_REPOSITORY_PREFIX + "/"):
            raise ContainerError(
                f"{reference} is not one of this installation's artifacts; prepare the "
                "environment with this provider"
            )
        repositories.add(repository)
    return sorted(repositories)


# A URL's query string: a pull's errors name the registry's presigned layer URLs, whose queries
# carry a temporary credential (and run to a couple of thousand characters, burying the cause).
_URL_QUERY = re.compile(r"(https?://[^\s?\"']+)\?[^\s\"']*")


def redact_url_queries(text: str) -> str:
    """`text` with every URL's query string replaced by a placeholder."""
    return _URL_QUERY.sub(r"\1?<query redacted>", text)


async def pull_all(
    connection: DockerConnection,
    references: Sequence[str],
    auth: Mapping[str, RegistryAuth],
    *,
    timeout_s: float,
    attempts: int = 2,
    retry_delay_s: float = 0.0,
) -> None:
    """Pull each reference by digest (the daemon checks the content against it), with the
    credentials for its repository. A pull that fails, times out, or loses the connection is
    retried after `retry_delay_s`, up to `attempts` in all, unless the image turns out to be
    present after all. The error names the pull's failure with URL query strings redacted.
    Cancellation is never caught."""
    for reference in references:
        credentials = auth[_repository_of(reference)]
        for attempt in range(1, attempts + 1):
            try:
                exit_code, _, stderr = await connection.run(
                    ["pull", "--quiet", reference], timeout_s=timeout_s, registry_auth=credentials
                )
                failure = None if exit_code == 0 else redact_url_queries(stderr.strip())[-2000:]
            except (TimeoutError, DockerConnectionLost) as exc:
                failure = f"{type(exc).__name__}: {exc}"
            if failure is None or await _present(connection, reference):
                break
            if attempt == attempts:
                raise ContainerError(f"docker pull {reference} failed: {failure}")
            await anyio.sleep(retry_delay_s)


async def _present(connection: DockerConnection, reference: str) -> bool:
    """Whether the image is on the daemon; False when that can't be told (the connection being
    down, say), so the caller retries."""
    try:
        exit_code, _, _ = await connection.run(["image", "inspect", reference], timeout_s=60.0)
    except (TimeoutError, DockerConnectionLost):
        return False
    return exit_code == 0


async def ec2_capacity(installation: deploy.Installation, *, max_vcpus: int) -> CapacityRegistry:
    """The capacity registry for an installation: create one per driver process and pass it to
    every provider (and coordinator) using that installation, so that they all share its
    `max_vcpus`. The budget covers only what goes through it; other processes on the account
    have their own, and the account's vCPU quota stays the ceiling across them."""
    stack = StackInfo.from_outputs(installation.stack, dict(deploy.outputs(installation)))
    session = await aws.call(aws.as_driver, installation.session, stack.driver_role)
    return CapacityRegistry(max_vcpus, inspector=ec2_inspector(session))


async def ec2_docker_provider(
    installation: deploy.Installation,
    *,
    capacity: CapacityRegistry,
    instance_type: str = "m7i.large",
    build_instance_type: str = "m7i.xlarge",
    policy: ProviderPolicy | None = None,
    lease_duration_s: float = DEFAULT_LEASE_DURATION_S,
    egress_network: HostNetwork | Literal["allowlists"] | None = "allowlists",
    relay_instance_type: str | None = "t3.small",
    owner: str = "behaviors",
    driver_timeout_s: float | None = DEFAULT_DRIVER_TIMEOUT_S,
) -> Ec2DockerProvider:
    """An `Ec2DockerProvider` for an installation, acting as its driver role, with the newest
    published host image. Its build and runtime hosts are charged to `capacity`, which the
    caller owns and shares between everything that should share a budget (`ec2_capacity`).

    Every host hears from this process while it is in use and powers itself off
    `driver_timeout_s` after it last did (5 minutes by default; None leaves a host whose driver
    is gone to its lease), so a driver that is killed leaves no instance running.

    `egress_network` is `Ec2DockerProvider.egress_network`. By default the host of an
    environment whose services were granted an allowlist reaches only what the allowlists name,
    through a relay on a second instance of `relay_instance_type` leased beside it (charged to
    `capacity` too; it must be of the hosts' architecture, to boot their image). None for
    `relay_instance_type` offers no relay; `HostNetwork.open()` for `egress_network` runs such
    an environment on a host with an open network instead."""
    outputs = deploy.outputs(installation)
    stack = StackInfo.from_outputs(installation.stack, dict(outputs))
    session = await aws.call(aws.as_driver, installation.session, stack.driver_role)
    image_id = await latest_host_image(session, stack, instance_type)
    if image_id is None:
        raise LeaseError("no published host image; run `behaviors-ec2 bake-ami`")
    build_image_id = await latest_host_image(session, stack, build_instance_type)
    if build_image_id is None:
        raise LeaseError(
            "no published host image for the build hosts; run `behaviors-ec2 bake-ami`"
        )
    images = await coordinator(
        session,
        stack,
        region=installation.region,
        build_push_role=outputs[names.OUTPUT_BUILD_PUSH_ROLE],
        pull_role=outputs[names.OUTPUT_PULL_ROLE],
        build_instance_type=build_instance_type,
        build_image_id=build_image_id,
        policy=policy if policy is not None else ProviderPolicy(),
        capacity=capacity,
        owner=owner,
        driver_timeout_s=driver_timeout_s,
    )
    instance = await instance_shape(session, instance_type)
    relay_instance = (
        await instance_shape(session, relay_instance_type)
        if relay_instance_type is not None
        else None
    )
    if relay_instance is not None and relay_instance.platform != instance.platform:
        raise LeaseError(
            f"relay hosts ({relay_instance_type}) run {relay_instance.platform}, and runtime "
            f"hosts ({instance_type}) run {instance.platform}; they boot the same host image, "
            "so choose instance types of one architecture"
        )
    if instance.platform != images.platform:
        raise LeaseError(
            f"runtime hosts ({instance_type}) run {instance.platform}, and build hosts "
            f"({build_instance_type}) build for {images.platform}; choose instance types of one "
            "architecture"
        )
    return Ec2DockerProvider(
        session=session,
        stack=stack,
        images=images,
        capacity=capacity,
        instance=instance,
        image_id=image_id,
        lease_duration_s=lease_duration_s,
        egress_network=egress_network,
        relay_instance=relay_instance,
        owner=owner,
        driver_timeout_s=driver_timeout_s,
    )
