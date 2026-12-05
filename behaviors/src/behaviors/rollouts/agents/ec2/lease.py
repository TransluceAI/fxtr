"""EC2 host leases: one instance from launch to termination, owned by one driver.

`lease_host` first checks that the installation may be used (deployed, compatible, not in
maintenance, its janitor healthy, and for runtime hosts the registry endpoints on), then
allocates a per-lease security group, launches the instance, waits for SSH (verified against the
host key the lease generated) and for cloud-init, turns the instance metadata service off,
checks the profile's restrictions, and only then hands the host over. Leaving the block
terminates the instance and removes the group.

A lease's deadline is fixed when it starts, and three things enforce it independently: the
lease cancels its own block in time to tear down before it, the host powers itself off at it,
and the janitor terminates whatever is still running after it.

A host whose driver is gone doesn't wait for its deadline: for as long as its block runs, the
lease sends the host heartbeats over SSH, and the host powers itself off once they have stopped
for `HostConfig.driver_timeout_s` (`driver_watch.py`).

Ownership begins before each request. Every resource's identity is fixed before the call that
creates it (the group's name, the instance's client token and creation tags), and the cleanup
that finds it by that identity is registered first, so a request whose reply is lost, a failure
at any later stage, or a cancellation still ends with the resource removed, or tagged for the
janitor.

A launch whose outcome is uncertain (a timeout, a lost reply, a server error) is retried with the
same client token in the same zone, which EC2 resolves to the original instance; an empty
listing doesn't prove there is none, since listings are eventually consistent. Only a definite
refusal (no capacity, instance type unsupported there) moves on to the next zone, with a new
token. When the account is out of quota, or no zone has capacity, the attempt is cleaned up and
the lease waits and starts over as a new lease (new id, new deadline), so waiting for capacity
never uses up a lease's lifetime.

Every host a lease may start is charged to the driver's `CapacityRegistry` (`capacity.py`): the
caller's allocation for the first launch, and a new allocation for each further launch identity
(another zone, or a new attempt after a refusal), which the lease may only start once the previous
launch is settled. A new allocation waits for the budget like any other reservation, unless the
caller's was reserved together with other hosts' (`CapacityRegistry.hold_together`): then a
refused launch's charge is kept for the one that replaces it. The lease reports what it learns
(requests sent, unknown outcomes, refusals, instances, termination) into each allocation;
`RunInstances` goes through a client without the SDK's own retries, so that every attempt's
outcome is seen.
"""

import contextlib
import functools
import ipaddress
import logging
import shlex
import shutil
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import anyio
import anyio.to_thread

from behaviors.rollouts.agents.containers.compose_cli import DockerConnection
from behaviors.rollouts.agents.containers.errors import ContainerError, EnvironmentExpired
from behaviors.rollouts.agents.containers.interfaces import ExecResult
from behaviors.rollouts.agents.containers.remote import (
    SshTarget,
    ssh_docker_connection,
    ssh_options,
)
from behaviors.rollouts.agents.driver_watch import (
    DEFAULT_DRIVER_TIMEOUT_S,
    HEARTBEAT_FILE,
    check_timeout,
    kept_alive,
)
from behaviors.rollouts.agents.ec2 import aws, deploy, names
from behaviors.rollouts.agents.ec2.bootstrap import (
    READINESS_COMMAND,
    SSH_USER,
    HostProfile,
    LeaseKeys,
    canary,
    generate_keys,
    record_host_address,
    user_data,
)
from behaviors.rollouts.agents.ec2.capacity import (
    Allocation,
    CapacityRegistry,
    InstanceShape,
)
from behaviors.rollouts.agents.ec2.janitor import Outcome, deletion_outcome, error_code

if TYPE_CHECKING:
    import boto3
    from mypy_boto3_cloudformation import CloudFormationClient
    from mypy_boto3_ec2 import EC2Client
    from mypy_boto3_ssm import SSMClient

logger = logging.getLogger(__name__)

# Errors that say EC2 will not place this instance in this zone; the next zone may.
_NO_CAPACITY = frozenset({"InsufficientInstanceCapacity", "Unsupported"})
# Errors that say the account can't run another instance now, in any zone: a wait, not a failure.
_OVER_QUOTA = frozenset({"VcpuLimitExceeded", "InstanceLimitExceeded"})
_CAPACITY_RETRY_S = 30.0
_CAPACITY_RETRY_MAX_S = 300.0
# Service responses after which the request may or may not have been carried out: server errors,
# and the codes AWS classifies as transient or throttling (as the SDK's retry handler does).
_UNCERTAIN = frozenset(
    {
        "InternalError",
        "InternalFailure",
        "ServiceUnavailable",
        "Unavailable",
        "RequestTimeout",
        "RequestTimeoutException",
        "PriorRequestNotComplete",
        "RequestLimitExceeded",
        "EC2ThrottledException",
        "Throttling",
        "ThrottlingException",
        "RequestThrottled",
        "RequestThrottledException",
        "TooManyRequestsException",
        "SlowDown",
    }
)
# Launch refusals that mean no instance was started: checks EC2 makes before launching
# (authorization, validation, capacity, quota). Any other response leaves the outcome unknown;
# `IdempotentParameterMismatch` in particular says the token was used before, so an instance may
# exist.
_LAUNCH_REFUSALS = frozenset(
    {"UnauthorizedOperation", "AuthFailure", "OptInRequired", "Blocked", "MissingParameter"}
)
_LAUNCH_ATTEMPTS = 6
_RETRY_S = 5.0
_SSH_WAIT_S = 600.0
_READINESS_TIMEOUT_S = 900.0
_METADATA_WAIT_S = 180.0
_CLEANUP_STEP_S = 900.0
# How long before its expiry a lease cancels its block, so its own teardown (which only needs to
# request termination in time) finishes before the host's timer and the janitor act.
TEARDOWN_RESERVE_S = 120.0


class LeaseError(ContainerError):
    """A lease could not be established or ended cleanly; the message says what was left."""


class LeaseExpired(LeaseError, EnvironmentExpired):
    """The lease reached its deadline: its block was cancelled and the host terminated."""


@dataclass(frozen=True)
class StackInfo:
    """What a lease needs from the installation's main stack."""

    stack: str
    runtime_vpc: str
    build_vpc: str
    runtime_subnets: tuple[str, ...]
    build_subnets: tuple[str, ...]
    endpoint_security_group: str
    driver_role: str
    records_bucket: str
    installation_id: str  # unique to this creation of the stack

    @classmethod
    def from_outputs(cls, stack: str, outputs: dict[str, str]) -> "StackInfo":
        return cls(
            stack=stack,
            runtime_vpc=outputs[names.OUTPUT_RUNTIME_VPC],
            build_vpc=outputs[names.OUTPUT_BUILD_VPC],
            runtime_subnets=tuple(outputs[names.OUTPUT_RUNTIME_SUBNETS].split(",")),
            build_subnets=tuple(outputs[names.OUTPUT_BUILD_SUBNETS].split(",")),
            endpoint_security_group=outputs[names.OUTPUT_ENDPOINT_SECURITY_GROUP],
            driver_role=outputs[names.OUTPUT_DRIVER_ROLE],
            records_bucket=outputs[names.OUTPUT_RECORDS_BUCKET],
            installation_id=outputs[names.OUTPUT_INSTALLATION_ID],
        )

    def vpc(self, profile: HostProfile) -> str:
        return self.runtime_vpc if profile is HostProfile.RUNTIME else self.build_vpc

    def subnets(self, profile: HostProfile) -> tuple[str, ...]:
        return self.runtime_subnets if profile is HostProfile.RUNTIME else self.build_subnets

    @property
    def account(self) -> str:
        return self.driver_role.split(":")[4]

    def registry(self, region: str) -> str:
        """The account's ECR registry host."""
        return f"{self.account}.dkr.ecr.{region}.amazonaws.com"


@dataclass(frozen=True)
class HostConfig:
    """What to lease.

    Attributes:
        profile: Where the host lives and what it may reach (see `HostProfile`).
        instance_type: The EC2 instance type; its size is the budget for everything on it.
        image_id: The machine image.
        deadline_s: How long the lease may live, from when it starts. Fixed then: the instance's
            expiry tag and the host's power-off timer are never extended, and the block is
            cancelled shortly before it.
        root_volume_gb: Root volume size (gp3, deleted with the instance).
        nested_virtualization: Expose KVM to the host (C8i/M8i/R8i), for microVM hosts.
        owner: Identifies the driver, recorded on every resource for people reading tags.
        capacity_wait_s: How long to keep retrying while the account is out of quota or no zone
            has capacity, before failing.
        driver_timeout_s: How long the host outlives a driver it has stopped hearing from, or
            None to leave such a host to its deadline.
        egress_to: Addresses and TCP ports a `RUNTIME` host may reach besides the registry:
            its egress relay. Other profiles have open egress and take none.
        dns_to: Addresses a `RUNTIME` host may send DNS queries to (port 53, UDP and TCP):
            its egress relay again, which answers for the names it carries.
    """

    profile: HostProfile
    instance_type: str
    image_id: str
    deadline_s: float
    root_volume_gb: int = 100
    nested_virtualization: bool = False
    owner: str = "behaviors"
    capacity_wait_s: float = 1800.0
    driver_timeout_s: float | None = DEFAULT_DRIVER_TIMEOUT_S
    egress_to: tuple[tuple[str, int], ...] = ()
    dns_to: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (self.egress_to or self.dns_to) and self.profile is not HostProfile.RUNTIME:
            raise ValueError(
                f"a {self.profile.value} host has open egress; egress_to and dns_to are for "
                "runtime hosts"
            )
        for address, port in self.egress_to:
            ipaddress.IPv4Address(address)
            if not 0 < port < 65536:
                raise ValueError(f"invalid port {port!r} in egress_to")
        for address in self.dns_to:
            ipaddress.IPv4Address(address)


class LeaseOwner:
    """Cleanups registered before each resource is requested, run in reverse on the way out.

    Each step is bounded, and a failing step doesn't stop the rest; what a step couldn't remove
    is left to the janitor, which finds it by its tags, and the failures are reported together."""

    def __init__(self) -> None:
        self._cleanups: list[tuple[str, Callable[[], Awaitable[None]]]] = []

    def add(self, description: str, cleanup: Callable[[], Awaitable[None]]) -> None:
        self._cleanups.append((description, cleanup))

    async def release(self) -> list[str]:
        """Run every cleanup (shielded); returns what failed."""
        failures: list[str] = []
        with anyio.CancelScope(shield=True):
            while self._cleanups:
                description, cleanup = self._cleanups.pop()
                try:
                    with anyio.fail_after(_CLEANUP_STEP_S):
                        await cleanup()
                except Exception as exc:
                    logger.warning("cleanup of %s failed: %s", description, exc)
                    failures.append(f"{description}: {type(exc).__name__}: {exc}")
        return failures


@dataclass
class Ec2HostLease:
    """A leased host, ready for use."""

    lease_id: str
    instance_id: str
    address: str
    config: HostConfig
    stack: StackInfo
    keys: LeaseKeys
    expires_at: datetime
    ec2: "EC2Client"
    security_group: str

    @property
    def ssh(self) -> SshTarget:
        return SshTarget(
            f"{SSH_USER}@{self.address}",
            identity_file=self.keys.client_key,
            known_hosts_file=self.keys.known_hosts,
            use_user_config=False,
        )

    async def run(
        self,
        command: str | Sequence[str],
        *,
        timeout_s: float = 300.0,
        input: bytes | None = None,
    ) -> ExecResult:
        """Run a command on the host (trusted access, over SSH); `input` is its stdin."""
        return await ssh_run(self.ssh, command, timeout_s=timeout_s, input=input)

    @contextlib.asynccontextmanager
    async def docker_connection(
        self, remote_socket: str = "/var/run/docker.sock"
    ) -> AsyncIterator[DockerConnection]:
        """A connection to a Docker daemon on this host. Before each reconnection it re-points
        the lease's SSH ingress rule at the driver's current address."""
        async with ssh_docker_connection(
            self.ssh, remote_socket=remote_socket, before_reconnect=self._follow_driver
        ) as connection:
            yield connection

    async def update_ingress(self, driver_address: str) -> None:
        """Make SSH from `driver_address`/32 the group's only ingress.

        It works from the group's actual rules, not from what this process last did, so running
        it again after any partial failure or lost reply converges. The new rule goes in before
        any other is removed, so the driver keeps access at either address meanwhile."""
        desired = f"{driver_address}/32"
        try:
            current = await _ssh_sources(self.ec2, self.security_group)
            if desired not in current:
                await _authorize_ssh(self.ec2, self.security_group, desired)
            for stale in sorted(current - {desired}):
                await _revoke_ssh(self.ec2, self.security_group, stale)
        except ContainerError:
            raise
        except Exception as exc:
            raise LeaseError(
                f"could not point lease {self.lease_id}'s SSH ingress at {desired}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc

    async def allow_ingress(self, cidr: str, port: int, protocol: str = "tcp") -> None:
        """Let `cidr` reach `port` on this host over `protocol` (`tcp` or `udp`), beside the
        driver's SSH (which `update_ingress` alone manages). Idempotent."""
        try:
            await aws.call(
                self.ec2.authorize_security_group_ingress,
                GroupId=self.security_group,
                IpPermissions=[_rule(protocol, port, cidr)],
            )
        except Exception as exc:
            if error_code(exc) == "InvalidPermission.Duplicate":
                return
            raise LeaseError(
                f"could not let {cidr} reach port {port} of lease {self.lease_id}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc

    async def _follow_driver(self) -> None:
        try:
            address = await public_address()
        except Exception as exc:
            raise LeaseError(f"could not look up the driver's address: {exc}") from exc
        await self.update_ingress(address)


def _rule(protocol: str, port: int, cidr: str) -> Any:
    return {
        "IpProtocol": protocol,
        "FromPort": port,
        "ToPort": port,
        "IpRanges": [{"CidrIp": cidr}],
    }


def _tcp(port: int, cidr: str) -> Any:
    return _rule("tcp", port, cidr)


def _ssh_from(cidr: str) -> Any:
    return _tcp(22, cidr)


async def _ssh_sources(ec2: "EC2Client", group: str) -> set[str]:
    found = await aws.call(ec2.describe_security_groups, GroupIds=[group])
    return {
        address_range.get("CidrIp", "")
        for described in found.get("SecurityGroups", [])
        for permission in described.get("IpPermissions", [])
        if permission.get("IpProtocol") == "tcp" and permission.get("FromPort") == 22
        for address_range in permission.get("IpRanges", [])
    }


async def _authorize_ssh(ec2: "EC2Client", group: str, cidr: str) -> None:
    try:
        await aws.call(
            ec2.authorize_security_group_ingress, GroupId=group, IpPermissions=[_ssh_from(cidr)]
        )
    except Exception as exc:
        if error_code(exc) != "InvalidPermission.Duplicate":  # already there: the goal is met
            raise


async def _revoke_ssh(ec2: "EC2Client", group: str, cidr: str) -> None:
    try:
        await aws.call(
            ec2.revoke_security_group_ingress, GroupId=group, IpPermissions=[_ssh_from(cidr)]
        )
    except Exception as exc:
        if error_code(exc) != "InvalidPermission.NotFound":  # already gone: the goal is met
            raise


async def ssh_run(
    target: SshTarget,
    command: str | Sequence[str],
    *,
    timeout_s: float,
    input: bytes | None = None,
) -> ExecResult:
    """Run `command` on the host. `input` is its stdin: the way to hand it a secret, which a
    command line would expose (to `ps`, and to logs)."""
    remote = command if isinstance(command, str) else shlex.join(command)
    argv = ["ssh", *ssh_options(target), target.destination, "--", remote]
    with anyio.fail_after(timeout_s):
        result = await anyio.run_process(argv, input=input, check=False)
    return ExecResult(
        stdout=result.stdout.decode(errors="replace"),
        stderr=result.stderr.decode(errors="replace"),
        exit_code=result.returncode,
    )


async def public_address() -> str:
    """This driver's public IPv4 address, as AWS sees it."""
    import urllib.request

    def lookup() -> str:
        with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10) as response:
            return response.read().decode().strip()

    return await anyio.to_thread.run_sync(lookup)


def launch_refused(error: Exception) -> bool:
    """Whether a `RunInstances` error means no instance was started: only refusals EC2 makes
    before launching count; anything else leaves the launch's outcome unknown."""
    code = error_code(error)
    if code is None or outcome_uncertain(error):
        return False
    return (
        code in _NO_CAPACITY
        or code in _OVER_QUOTA
        or code in _LAUNCH_REFUSALS
        or code.startswith("Invalid")  # request validation: InvalidAMIID.NotFound and the like
    )


def _http_status(error: Exception) -> int | None:
    response = getattr(error, "response", None)
    if not isinstance(response, dict):
        return None
    metadata = cast(dict[str, Any], response).get("ResponseMetadata", {})
    status = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
    return status if isinstance(status, int) else None


def outcome_uncertain(error: Exception) -> bool:
    """Whether the request may have been carried out despite the error."""
    code = error_code(error)
    if code is not None:
        status = _http_status(error)
        return code in _UNCERTAIN or (
            status is not None and (status >= 500 or status in (408, 429))
        )
    # No service reply at all: a timeout or a dropped connection.
    return type(error).__module__.startswith(("botocore", "urllib3")) or isinstance(
        error, (TimeoutError, ConnectionError)
    )


@dataclass
class Ec2Inspector:
    """EC2's current view, for `CapacityRegistry` reconciliation."""

    ec2: "EC2Client"

    async def instance_state(self, instance_id: str) -> str | None:
        instance = await _describe(self.ec2, instance_id)
        return instance.get("State", {}).get("Name") if instance is not None else None

    async def instances_for_token(self, token: str) -> list[tuple[str, str]]:
        found = await aws.call(
            self.ec2.describe_instances, Filters=[{"Name": "client-token", "Values": [token]}]
        )
        return [
            (instance.get("InstanceId", ""), instance.get("State", {}).get("Name", ""))
            for reservation in found.get("Reservations", [])
            for instance in reservation.get("Instances", [])
        ]


def ec2_inspector(session: "boto3.Session") -> Ec2Inspector:
    return Ec2Inspector(aws.client(session, "ec2"))


# The image platform an instance architecture runs.
_PLATFORMS = {"x86_64": "linux/amd64", "arm64": "linux/arm64"}


async def instance_shape(session: "boto3.Session", instance_type: str) -> InstanceShape:
    """The instance type's vCPUs, memory and image platform."""
    ec2: EC2Client = aws.client(session, "ec2")
    found = await aws.call(ec2.describe_instance_types, InstanceTypes=[instance_type])
    types = found.get("InstanceTypes", [])
    if not types:
        raise LeaseError(f"EC2 doesn't know the instance type {instance_type!r}")
    architectures = types[0].get("ProcessorInfo", {}).get("SupportedArchitectures", [])
    platform = next((_PLATFORMS[a] for a in architectures if a in _PLATFORMS), None)
    if platform is None:
        raise LeaseError(f"{instance_type} supports none of {sorted(_PLATFORMS)}")
    return InstanceShape(
        instance_type=instance_type,
        vcpus=int(types[0].get("VCpuInfo", {}).get("DefaultVCpus", 0)),
        memory_mb=int(types[0].get("MemoryInfo", {}).get("SizeInMiB", 0)),
        platform=platform,
    )


class _NoCapacity(Exception):
    pass


class _CapacityRefused(LeaseError):
    """No instance now: the account is out of quota, or no zone has capacity."""


class _LaunchUnsettled(LeaseError):
    """The launch's outcome is still unknown: an instance may exist that no listing shows yet."""


async def check_installation(
    session: "boto3.Session",
    stack: StackInfo,
    profile: HostProfile,
    *,
    minimum_version: tuple[int, int] | None = None,
) -> None:
    """Refuse to lease from an installation that can't back a lease now (`deploy.lease_blockers`),
    read fresh: maintenance can begin, and the janitor stall, at any time. `minimum_version` is
    for callers relying on something a later minor version added."""
    cloudformation: CloudFormationClient = aws.client(session, "cloudformation")
    ssm: SSMClient = aws.client(session, "ssm")
    state = await aws.call(deploy.describe_stack, cloudformation, stack.stack)
    heartbeat = await aws.call(deploy.read_heartbeat, ssm, state) if state is not None else None
    blockers = deploy.lease_blockers(
        stack.stack,
        state,
        heartbeat,
        datetime.now(UTC),
        needs_registry=profile is HostProfile.RUNTIME,
        minimum_version=minimum_version,
    )
    if blockers:
        raise LeaseError(f"can't lease a {profile.value} host: " + "; ".join(blockers))


@contextlib.asynccontextmanager
async def lease_host(
    session: "boto3.Session", stack: StackInfo, config: HostConfig, *, allocation: Allocation
) -> AsyncIterator[Ec2HostLease]:
    """Lease one host for the duration of the block (see the module docstring), as the
    installation's driver role whatever credentials `session` holds (`aws.as_driver`), so the
    driver role's limits, the maintenance deny included, apply to every driver. `allocation` is
    the host's charge in the caller's `CapacityRegistry` (see the module docstring).

    Shortly before the lease's deadline the block is cancelled, the host is terminated, and
    `LeaseExpired` is raised."""
    driver = await aws.call(aws.as_driver, session, stack.driver_role)
    async with _lease(driver, stack, config, allocation) as lease:
        yield lease


@contextlib.asynccontextmanager
async def lease_host_as_installer(
    session: "boto3.Session", stack: StackInfo, config: HostConfig
) -> AsyncIterator[Ec2HostLease]:
    """`lease_host` with the installer's own credentials, for the installer's operations (baking
    the host image) only."""
    # Outside any driver's budget; its charges are only tracked for the lease's own rules.
    registry = CapacityRegistry(max_vcpus=1 << 30, min_launch_interval_s=0.0)
    async with registry.hold(InstanceShape(config.instance_type, 0, 0)) as allocation:
        async with _lease(session, stack, config, allocation) as lease:
            yield lease


@contextlib.asynccontextmanager
async def _lease(
    session: "boto3.Session",
    stack: StackInfo,
    config: HostConfig,
    allocation: Allocation,
) -> AsyncIterator[Ec2HostLease]:
    if config.deadline_s <= TEARDOWN_RESERVE_S:
        raise LeaseError(f"a lease needs a deadline over {TEARDOWN_RESERVE_S}s")
    try:
        check_timeout(config.driver_timeout_s)
    except ValueError as exc:
        raise LeaseError(str(exc)) from exc
    if config.nested_virtualization:
        _require_nested_virtualization_support()
    give_up_at = anyio.current_time() + config.capacity_wait_s
    backoff = _CAPACITY_RETRY_S
    capacity = _LeaseCapacity(allocation)
    try:
        while True:
            # Before the lease's clock starts: a new attempt is a new launch, charged anew (which
            # may wait for the budget).
            await capacity.for_new_launch()
            await check_installation(
                session,
                stack,
                config.profile,
                minimum_version=(
                    names.RUNTIME_PULL_VERSION if config.profile is HostProfile.RUNTIME else None
                ),
            )
            lease_id = uuid.uuid4().hex
            now = datetime.now(UTC)
            expires_at = now + timedelta(seconds=config.deadline_s)
            lifetime = anyio.CancelScope(
                deadline=anyio.current_time() + config.deadline_s - TEARDOWN_RESERVE_S
            )
            handed_over = False
            try:
                with lifetime:
                    async with _lease_until_cancelled(
                        session, stack, config, lease_id, expires_at, capacity
                    ) as lease:
                        handed_over = True
                        beat = functools.partial(_heartbeat, lease)
                        async with kept_alive(beat, timeout_s=config.driver_timeout_s):
                            yield lease
            except _CapacityRefused as exc:
                if handed_over:
                    raise
                if anyio.current_time() + backoff > give_up_at:
                    raise LeaseError(
                        f"no {config.instance_type} capacity for "
                        f"{int(config.capacity_wait_s)}s: {exc}"
                    ) from exc
                logger.info(
                    "no capacity for lease %s (%s); retrying in %.0fs", lease_id, exc, backoff
                )
                await anyio.sleep(backoff)
                backoff = min(backoff * 2, _CAPACITY_RETRY_MAX_S)
                continue
            if lifetime.cancelled_caught:
                raise LeaseExpired(
                    f"lease {lease_id} reached its deadline ({expires_at:%H:%M:%S} UTC); its "
                    "block was cancelled and its host terminated"
                )
            return
    finally:
        capacity.detach_created()


async def _heartbeat(lease: Ec2HostLease) -> None:
    """Tell the host's driver watch its driver is alive; raises if that didn't reach it."""
    touched = await lease.run(["sudo", "-n", "touch", HEARTBEAT_FILE], timeout_s=30.0)
    if touched.exit_code != 0:
        raise LeaseError(
            f"the heartbeat to {lease.instance_id} exited with code {touched.exit_code}: "
            f"{touched.stderr.strip()[-200:]}"
        )


@contextlib.asynccontextmanager
async def _lease_until_cancelled(
    session: "boto3.Session",
    stack: StackInfo,
    config: HostConfig,
    lease_id: str,
    expires_at: datetime,
    capacity: "_LeaseCapacity",
) -> AsyncIterator[Ec2HostLease]:
    owner = LeaseOwner()
    keys = generate_keys(lease_id)

    async def remove_keys() -> None:
        shutil.rmtree(keys.directory, ignore_errors=True)

    owner.add("the lease's local keys", remove_keys)
    ec2: EC2Client = aws.client(session, "ec2")
    # Without the SDK's own retries: each attempt's outcome must reach the allocation.
    launcher: EC2Client = aws.client(session, "ec2", sdk_retries=False)
    now = datetime.now(UTC)
    tags = {
        names.TAG_MANAGED: "true",
        names.TAG_STACK: stack.stack,
        names.TAG_LEASE: lease_id,
        names.TAG_OWNER: config.owner,
        names.TAG_EXPIRES_AT: expires_at.isoformat(timespec="seconds"),
        names.TAG_CREATED_AT: now.isoformat(timespec="seconds"),
        "Name": f"behaviors-{config.profile.value}-{lease_id[:8]}",
    }
    lease: Ec2HostLease | None = None
    try:
        driver = await public_address()
        group = await _allocate_security_group(ec2, owner, stack, config.profile, lease_id, tags)
        await _set_rules(ec2, stack, config, group, driver)
        instance_id = await _launch(
            ec2,
            launcher,
            owner,
            stack,
            config,
            lease_id,
            group,
            tags,
            user_data(
                keys,
                expires_at=expires_at,
                driver_timeout_s=config.driver_timeout_s,
                # The first heartbeat follows the wait for SSH and for cloud-init.
                first_heartbeat_s=_SSH_WAIT_S + _READINESS_TIMEOUT_S,
            ),
            capacity,
            expires_at,
        )
        address = await _wait_for_address(ec2, instance_id)
        lease = Ec2HostLease(
            lease_id=lease_id,
            instance_id=instance_id,
            address=address,
            config=config,
            stack=stack,
            keys=keys,
            expires_at=expires_at,
            ec2=ec2,
            security_group=group,
        )
        await _bootstrap(lease)
        await _disable_metadata(ec2, instance_id)
        await _verify(lease, ec2)
    except BaseException as exc:
        failures = await owner.release()
        if failures:
            logger.warning("lease %s left resources for the janitor: %s", lease_id, failures)
        if isinstance(exc, Exception) and not isinstance(exc, ContainerError):
            raise LeaseError(f"lease {lease_id} failed: {exc}") from exc
        raise
    try:
        yield lease
    finally:
        failures = await owner.release()
        if failures:
            raise LeaseError(
                f"lease {lease_id} ended, but cleanup left work for the janitor: "
                + "; ".join(failures)
            )


def _require_nested_virtualization_support() -> None:
    import botocore.session

    model: Any = botocore.session.get_session().get_service_model("ec2")
    members = model.shape_for("CpuOptionsRequest").members
    if "NestedVirtualization" not in members:
        import botocore

        raise LeaseError(
            f"botocore {botocore.__version__} predates EC2's NestedVirtualization option; "
            "nested virtualization needs a newer botocore"
        )


async def _allocate_security_group(
    ec2: "EC2Client",
    owner: LeaseOwner,
    stack: StackInfo,
    profile: HostProfile,
    lease_id: str,
    tags: dict[str, str],
) -> str:
    name = f"behaviors-{lease_id}"
    vpc = stack.vpc(profile)

    async def find() -> str | None:
        found = await aws.call(
            ec2.describe_security_groups,
            Filters=[
                {"Name": "group-name", "Values": [name]},
                {"Name": "vpc-id", "Values": [vpc]},
            ],
        )
        groups = found.get("SecurityGroups", [])
        return groups[0].get("GroupId") if groups else None

    async def delete() -> None:
        group_id = await find()
        if group_id is not None:
            await _delete_group(ec2, group_id)

    owner.add(f"security group {name}", delete)
    try:
        created = await aws.call(
            ec2.create_security_group,
            GroupName=name,
            Description=f"behaviors lease {lease_id}",
            VpcId=vpc,
            TagSpecifications=[
                {
                    "ResourceType": "security-group",
                    "Tags": [{"Key": k, "Value": v} for k, v in tags.items()],
                }
            ],
        )
        return created.get("GroupId", "")
    except Exception as exc:
        if not outcome_uncertain(exc):
            raise
        for _ in range(_LAUNCH_ATTEMPTS):
            group_id = await find()
            if group_id is not None:
                return group_id
            await anyio.sleep(_RETRY_S)
        raise LeaseError(f"could not tell whether security group {name} was created") from exc


async def _delete_group(ec2: "EC2Client", group_id: str) -> None:
    """Delete a security group, waiting out a terminating instance that still holds it (the
    cleanup step's own deadline bounds the wait)."""
    while True:
        try:
            await aws.call(ec2.delete_security_group, GroupId=group_id)
            return
        except Exception as exc:
            outcome = deletion_outcome(exc)
            if outcome is Outcome.ABSENT:
                return
            if outcome is Outcome.FAILED:
                raise
        await anyio.sleep(_RETRY_S)


async def _s3_prefix_list(ec2: "EC2Client") -> str:
    region = ec2.meta.region_name
    found = await aws.call(
        ec2.describe_managed_prefix_lists,
        Filters=[{"Name": "prefix-list-name", "Values": [f"com.amazonaws.{region}.s3"]}],
    )
    for prefix_list in found.get("PrefixLists", []):
        return prefix_list.get("PrefixListId", "")
    raise LeaseError(f"no S3 prefix list in {region}")


async def _set_rules(
    ec2: "EC2Client", stack: StackInfo, config: HostConfig, group: str, driver: str
) -> None:
    """SSH in from the driver only. Runtime hosts get no egress except HTTPS to the registry's
    endpoints and S3 (for layers), TCP to each address and port in `config.egress_to` and DNS
    to each address in `config.dns_to` (the host's egress relay); other profiles keep the
    default open egress."""
    await _authorize_ssh(ec2, group, f"{driver}/32")
    if config.profile is not HostProfile.RUNTIME:
        return
    await aws.call(
        ec2.revoke_security_group_egress,
        GroupId=group,
        IpPermissions=[{"IpProtocol": "-1", "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}],
    )
    await aws.call(
        ec2.authorize_security_group_egress,
        GroupId=group,
        IpPermissions=[
            {
                "IpProtocol": "tcp",
                "FromPort": 443,
                "ToPort": 443,
                "PrefixListIds": [{"PrefixListId": await _s3_prefix_list(ec2)}],
            },
            {
                "IpProtocol": "tcp",
                "FromPort": 443,
                "ToPort": 443,
                "UserIdGroupPairs": [{"GroupId": stack.endpoint_security_group}],
            },
            *(_tcp(port, f"{address}/32") for address, port in config.egress_to),
            *(
                _rule(protocol, 53, f"{address}/32")
                for address in config.dns_to
                for protocol in ("tcp", "udp")
            ),
        ],
    )


async def _lease_instances(ec2: "EC2Client", lease_id: str, extra: Sequence[Any] = ()) -> list[str]:
    found = await aws.call(
        ec2.describe_instances,
        Filters=[
            {"Name": f"tag:{names.TAG_LEASE}", "Values": [lease_id]},
            {
                "Name": "instance-state-name",
                "Values": ["pending", "running", "stopping", "stopped"],
            },
            *extra,
        ],
    )
    return [
        instance.get("InstanceId", "")
        for reservation in found.get("Reservations", [])
        for instance in reservation.get("Instances", [])
    ]


async def _launch(
    ec2: "EC2Client",
    launcher: "EC2Client",
    owner: LeaseOwner,
    stack: StackInfo,
    config: HostConfig,
    lease_id: str,
    group: str,
    tags: dict[str, str],
    host_user_data: str,
    capacity: "_LeaseCapacity",
    expires_at: datetime,
) -> str:
    registry = capacity.registry

    async def terminate_lease_instances() -> None:
        mine = [a for a in capacity.bound if a.lease_id == lease_id]
        # A launch whose outcome is unknown may have made an instance after all: look it up by
        # its token, which also finds one already terminated.
        for allocation in mine:
            if not allocation.instance_id and (allocation.uncertain or allocation.in_flight):
                found = await _instances_with_token(ec2, allocation.token, include_ended=True)
                if found:
                    registry.launched(allocation, found[0])
        # The launches' own answers first: a new instance can be missing from tag listings, and
        # even unknown by ID, for a while after launch.
        known = [a.instance_id for a in mine if a.instance_id]
        instances = sorted({*known, *await _lease_instances(ec2, lease_id)})
        if instances:
            await _request_termination(ec2, instances)
            await _wait_terminated(ec2, instances)
        # Only now: an allocation stays charged until its instance is terminated. One whose
        # launch outcome is still unknown stays charged; reconciliation settles it later.
        for allocation in mine:
            if allocation.instance_id in instances:
                registry.terminated(allocation)

    owner.add(f"lease {lease_id}'s instances", terminate_lease_instances)
    tag_list = [{"Key": k, "Value": v} for k, v in tags.items()]
    base: dict[str, Any] = {
        "ImageId": config.image_id,
        "InstanceType": config.instance_type,
        "MinCount": 1,
        "MaxCount": 1,
        "UserData": host_user_data,  # boto3 base64-encodes it
        "InstanceInitiatedShutdownBehavior": "terminate",
        "MetadataOptions": {
            "HttpTokens": "required",
            "HttpPutResponseHopLimit": 1,
            "HttpEndpoint": "enabled",
        },
        "BlockDeviceMappings": [
            {
                "DeviceName": "/dev/sda1",
                "Ebs": {
                    "VolumeSize": config.root_volume_gb,
                    "VolumeType": "gp3",
                    "DeleteOnTermination": True,
                },
            }
        ],
        "TagSpecifications": [
            {"ResourceType": kind, "Tags": tag_list}
            for kind in ("instance", "volume", "network-interface")
        ],
    }
    if config.nested_virtualization:
        base["CpuOptions"] = {"NestedVirtualization": "enabled"}
    refusals: list[str] = []
    for index, subnet in enumerate(stack.subnets(config.profile)):
        parameters = {
            **base,
            "NetworkInterfaces": [
                {
                    "DeviceIndex": 0,
                    "SubnetId": subnet,
                    "Groups": [group],
                    "AssociatePublicIpAddress": True,
                }
            ],
        }
        allocation = await capacity.for_new_launch()
        registry.bind(
            allocation,
            lease_id=lease_id,
            token=f"{lease_id}-{index}",
            subnet=subnet,
            expires_at=expires_at,
        )
        capacity.bound.append(allocation)
        try:
            return await _launch_in_zone(ec2, launcher, parameters, registry, allocation)
        except _NoCapacity as exc:
            refusals.append(f"{subnet}: {exc}")
    raise _CapacityRefused(f"no zone could place {config.instance_type}: " + "; ".join(refusals))


@dataclass
class _LeaseCapacity:
    """The allocations one lease charges: the caller's, then one per further launch identity."""

    current: Allocation
    created: list[Allocation] = field(default_factory=list[Allocation])
    bound: list[Allocation] = field(default_factory=list[Allocation])
    registry: CapacityRegistry = field(init=False)

    def __post_init__(self) -> None:
        self.registry = _registry_of(self.current)

    async def for_new_launch(self) -> Allocation:
        """The allocation for a new launch identity: the current one while nothing was sent with
        it; otherwise a new one, and only once the current one's launch is settled (released),
        so that two possible instances never share one charge."""
        if not self.current.token:
            return self.current
        if not self.current.released:
            raise LeaseError(
                f"{self.current.describe()} isn't settled; another launch would need its own "
                "allocation while this one may still have an instance"
            )
        allocation = await self.registry.reserve(self.current.shape, replacing=self.current)
        self.created.append(allocation)
        self.current = allocation
        return allocation

    def detach_created(self) -> None:
        for allocation in self.created:
            self.registry.detach(allocation)


def _registry_of(allocation: Allocation) -> CapacityRegistry:
    registry = allocation.registry
    if registry is None:
        raise LeaseError(f"allocation {allocation.id} belongs to no registry")
    return registry


async def _launch_in_zone(
    ec2: "EC2Client",
    launcher: "EC2Client",
    parameters: dict[str, Any],
    registry: CapacityRegistry,
    allocation: Allocation,
) -> str:
    """Launch with the allocation's one client token until EC2 gives a definite answer."""
    token = allocation.token
    last: Exception | None = None
    for attempt in range(_LAUNCH_ATTEMPTS):
        registry.sending(allocation)
        try:
            launched = await aws.call(launcher.run_instances, ClientToken=token, **parameters)
        except Exception as exc:
            if not launch_refused(exc):
                registry.uncertain(allocation)
                last = exc
            else:
                if allocation.uncertain:
                    # A refusal of this request says nothing about an earlier one that may have
                    # gone through; only finding its instance settles it.
                    found = await _instances_with_token(ec2, token)
                    if found:
                        registry.launched(allocation, found[0])
                        return found[0]
                    raise _LaunchUnsettled(
                        f"EC2 refused a retry of a launch whose earlier outcome is unknown "
                        f"({exc}); its capacity stays charged until it is settled"
                    ) from exc
                registry.refused(allocation)
                code = error_code(exc)
                if code in _NO_CAPACITY:
                    raise _NoCapacity(str(exc)) from exc
                if code in _OVER_QUOTA:
                    raise _CapacityRefused(str(exc)) from exc
                raise LeaseError(f"EC2 refused the launch: {exc}") from exc
        else:
            for instance in launched.get("Instances", []):
                instance_id = instance.get("InstanceId", "")
                registry.launched(allocation, instance_id)
                return instance_id
            raise LeaseError("EC2 accepted the launch but returned no instance")
        found = await _instances_with_token(ec2, token)
        if found:
            registry.launched(allocation, found[0])
            return found[0]
        if attempt + 1 < _LAUNCH_ATTEMPTS:
            await anyio.sleep(_RETRY_S)
    raise _LaunchUnsettled(
        f"launch outcome still unknown after {_LAUNCH_ATTEMPTS} attempts ({last}); any instance it "
        "started carries the lease's tags and is terminated on the way out or by the janitor"
    )


async def _instances_with_token(
    ec2: "EC2Client", token: str, *, include_ended: bool = False
) -> list[str]:
    found = await aws.call(
        ec2.describe_instances, Filters=[{"Name": "client-token", "Values": [token]}]
    )
    return [
        instance.get("InstanceId", "")
        for reservation in found.get("Reservations", [])
        for instance in reservation.get("Instances", [])
        if include_ended or instance.get("State", {}).get("Name") != "terminated"
    ]


async def _request_termination(ec2: "EC2Client", instances: list[str]) -> None:
    """Have EC2 accept the termination of `instances`, retrying while it doesn't know an instance
    it just launched yet (the cleanup step's deadline bounds the retries)."""
    while True:
        try:
            await aws.call(ec2.terminate_instances, InstanceIds=instances)
            return
        except Exception as exc:
            if error_code(exc) != "InvalidInstanceID.NotFound":
                raise
        await anyio.sleep(_RETRY_S)


async def _wait_terminated(ec2: "EC2Client", instances: list[str]) -> None:
    await aws.call(
        ec2.get_waiter("instance_terminated").wait,
        InstanceIds=instances,
        WaiterConfig={"Delay": 10, "MaxAttempts": 60},
    )


async def _describe(ec2: "EC2Client", instance_id: str) -> Any | None:
    """The instance's description, or None while EC2 doesn't list it yet (just after launch)."""
    try:
        found = await aws.call(ec2.describe_instances, InstanceIds=[instance_id])
    except Exception as exc:
        if error_code(exc) == "InvalidInstanceID.NotFound":
            return None
        raise
    for reservation in found.get("Reservations", []):
        for instance in reservation.get("Instances", []):
            return instance
    return None


async def _wait_for_address(ec2: "EC2Client", instance_id: str) -> str:
    with anyio.fail_after(_SSH_WAIT_S):
        while True:
            instance = await _describe(ec2, instance_id)
            if instance is not None:
                state = instance.get("State", {}).get("Name")
                if state in ("shutting-down", "terminated"):
                    raise LeaseError(f"{instance_id} is {state} before it was ready")
                address = instance.get("PublicIpAddress")
                if address and state == "running":
                    return address
            await anyio.sleep(_RETRY_S)


async def _bootstrap(lease: Ec2HostLease) -> None:
    """Wait for SSH, verified against the lease's host key, then for cloud-init to finish."""
    record_host_address(lease.keys, lease.address)
    last = ""
    with anyio.fail_after(_SSH_WAIT_S):
        while True:
            result = await lease.run(["true"], timeout_s=60.0)
            if result.exit_code == 0:
                break
            last = result.stderr.strip()
            if (
                "host key verification failed" in last.lower()
                or "identification has changed" in last.lower()
            ):
                raise LeaseError(f"{lease.address} presented a host key this lease did not issue")
            await anyio.sleep(_RETRY_S)
    logger.debug("ssh to %s answered (last error before that: %s)", lease.address, last)
    ready = await lease.run(READINESS_COMMAND, timeout_s=_READINESS_TIMEOUT_S)
    # 2 means cloud-init finished with recoverable warnings (deprecated keys, say).
    if ready.exit_code not in (0, 2):
        raise LeaseError(f"cloud-init failed on {lease.instance_id}: {ready.stdout}{ready.stderr}")


async def _disable_metadata(ec2: "EC2Client", instance_id: str) -> None:
    """Turn the metadata service off and wait until EC2 reports the change applied."""
    await aws.call(
        ec2.modify_instance_metadata_options, InstanceId=instance_id, HttpEndpoint="disabled"
    )
    with anyio.fail_after(_METADATA_WAIT_S):
        while True:
            options = await _metadata_options(ec2, instance_id)
            if options.get("State") == "applied" and options.get("HttpEndpoint") == "disabled":
                return
            await anyio.sleep(_RETRY_S)


async def _metadata_options(ec2: "EC2Client", instance_id: str) -> dict[str, Any]:
    instance = await _describe(ec2, instance_id)
    return dict(instance.get("MetadataOptions", {})) if instance is not None else {}


async def _verify(lease: Ec2HostLease, ec2: "EC2Client") -> None:
    """The AWS API's view first (no instance profile, metadata off, the group's rules), then the
    profile's canary on the host, while nothing untrusted has run there."""
    instance = await _describe(ec2, lease.instance_id)
    if instance is None:
        raise LeaseError(f"{lease.instance_id} is not listed")
    if instance.get("IamInstanceProfile"):
        raise LeaseError(f"{lease.instance_id} has an instance profile")
    if instance.get("MetadataOptions", {}).get("HttpEndpoint") != "disabled":
        raise LeaseError(f"{lease.instance_id} still has its metadata service on")
    if lease.config.profile is HostProfile.RUNTIME:
        groups = await aws.call(ec2.describe_security_groups, GroupIds=[lease.security_group])
        egress = [
            permission
            for group in groups.get("SecurityGroups", [])
            for permission in group.get("IpPermissionsEgress", [])
        ]
        for permission in egress:
            if any(r.get("CidrIp") == "0.0.0.0/0" for r in permission.get("IpRanges", [])):
                raise LeaseError(f"runtime host {lease.instance_id} has open egress")
    strays = [i for i in await _lease_instances(ec2, lease.lease_id) if i != lease.instance_id]
    if strays:
        # Late arrivals from earlier launch attempts; this lease owns them, so it ends them.
        await aws.call(ec2.terminate_instances, InstanceIds=strays)
    region = ec2.meta.region_name
    check = canary(
        lease.config.profile,
        registry=lease.stack.registry(region),
        region=region,
        driver_watch=lease.config.driver_timeout_s is not None,
    )
    result = await lease.run(check, timeout_s=120.0)
    if result.exit_code != 0:
        raise LeaseError(
            f"{lease.config.profile.value} host {lease.instance_id} failed its canary "
            f"({check}): {result.stdout}{result.stderr}"
        )
