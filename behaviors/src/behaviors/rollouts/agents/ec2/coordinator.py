"""Preparing a spec for EC2 hosts: every image it runs, in ECR, referenced by digest.

`ImageCoordinator.prepare(spec)` returns a `PreparedEnvironment` whose image references are ECR
digests a runtime host can pull, each with its stored copy (`StoredImage`: the artifact, its
repository, and the manifest and config digests). For the spec's build unit and each of its
imports it uses the published artifact a hint names; for anything missing it takes the building
marker (or waits for whoever holds it), creates the artifact's record (`writing`) and repository,
does the work on one build lease, and then, as trusted code, reads the pushed digests back from
ECR (each image's config digest from ECR's copy of its manifest), checks each import's against
its source, locks the repository against writes, publishes the record and points the hint at it.
A writer that fails marks its artifacts failed; one that dies leaves them `writing`, and the
janitor fails them once `writing_until` passes.

The build host is assumed compromisable. It gets push credentials only once its build is done,
scoped to its own artifact's repository; it gets no S3 or IAM access, and what it pushed is used
only by specs with the same build unit (or, for imports, only if the digest matches).
"""

import contextlib
import json
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

import anyio

from behaviors.rollouts.agents.containers.compose_cli import DockerConnection, RegistryAuth
from behaviors.rollouts.agents.containers.docker import DockerProvider, sidecar_images
from behaviors.rollouts.agents.containers.policy import ProviderPolicy, admit
from behaviors.rollouts.agents.containers.prepared import PreparedEnvironment, StoredImage
from behaviors.rollouts.agents.containers.spec import EnvironmentSpec
from behaviors.rollouts.agents.driver_watch import DEFAULT_DRIVER_TIMEOUT_S
from behaviors.rollouts.agents.ec2 import names
from behaviors.rollouts.agents.ec2.artifacts import (
    FAILED,
    PUBLISHED,
    WRITING,
    ArtifactError,
    Markers,
    Records,
    Registry,
    artifact_key,
    build_unit,
    import_prefix,
    imports,
    new_artifact,
    owner_tag,
    point_hint,
    published_artifact,
    repository_name,
    source_digest,
    touch_artifact,
    unit_prefix,
)
from behaviors.rollouts.agents.ec2.bootstrap import HostProfile
from behaviors.rollouts.agents.ec2.capacity import Allocation, CapacityRegistry, InstanceShape
from behaviors.rollouts.agents.ec2.lease import (
    Ec2HostLease,
    HostConfig,
    StackInfo,
    check_installation,
    instance_shape,
    lease_host,
)

if TYPE_CHECKING:
    import boto3


class BuildHost(Protocol):
    """Where builds and imports run: the build lease's daemon, and the host itself."""

    @property
    def platform(self) -> str: ...

    async def build(self, spec: EnvironmentSpec) -> None:
        """Make every recipe of the spec present on the host's daemon."""
        ...

    async def push(self, local: str, target: str, auth: RegistryAuth) -> None:
        """Tag the local image `local` as `target` and push it."""
        ...

    async def copy(self, source: str, target: str, auth: RegistryAuth) -> None:
        """Copy `source` to `target` registry-to-registry, keeping its manifest digest."""
        ...


# Leases a build host charged to the given allocation.
BuildHosts = Callable[[Allocation], AbstractAsyncContextManager[BuildHost]]


@dataclass
class _Need:
    """One artifact the spec needs: its build unit, or one import."""

    prefix: str  # where its hint and building marker live
    origin: str  # "build" | "import"
    identity: dict[str, str]  # recorded on the artifact: the unit ID, or the source
    keys: list[str]  # the artifact's images: recipes, or the one source digest
    source: str = ""  # an import's source reference
    artifact: dict[str, Any] | None = None  # the published artifact, once known
    artifact_id: str = ""


@dataclass
class ImageCoordinator:
    """Turns specs into `PreparedEnvironment`s backed by ECR (see the module docstring).

    Attributes:
        registry: ECR, as the driver.
        records: The installation's records bucket.
        build_hosts: Leases a build host for the duration of a block.
        capacity: The driver's host budget, shared with its runtime hosts. A build's hold is
            taken before its building markers, so a build waiting for capacity never holds a
            marker (whose deadline would be running meanwhile).
        build_shape: The build hosts' instance shape.
        policy: The provider policy specs are admitted under.
        platform: The platform images are built and pulled for; it must be the build hosts' and
            the runtime hosts'.
        owner: Recorded on artifacts and markers, for people reading them.
        work_deadline: How long a writer may take, from creating its artifacts to publishing
            them; the janitor fails it after that. Building markers last as long.
        wait_s: How long to wait for another driver's build of the same unit.
    """

    registry: Registry
    records: Records
    build_hosts: BuildHosts
    capacity: CapacityRegistry
    build_shape: InstanceShape
    policy: ProviderPolicy
    platform: str = "linux/amd64"
    owner: str = "behaviors"
    work_deadline: timedelta = timedelta(hours=3)
    wait_s: float = 3 * 3600.0
    poll_s: float = 15.0
    report: Callable[[str], None] = field(default=lambda _: None)

    async def prepare(self, spec: EnvironmentSpec, *, refresh: bool = False) -> PreparedEnvironment:
        """Every image `spec` runs, in ECR. `refresh` rebuilds the build unit instead of using a
        published artifact (pins made earlier keep theirs); imports are identified by their
        verified digest, so they are never redone."""
        admitted = admit(spec, self.policy)
        unit = build_unit(spec, self.platform)
        sources = imports(spec)
        needs: list[_Need] = []
        if unit is not None:
            needs.append(
                _Need(unit_prefix(unit.unit_id), "build", {"unit_id": unit.unit_id}, unit.recipes)
            )
        # One import per digest, however many references name it (postgres@..., and
        # docker.io/library/postgres@...): imports are keyed, and their markers held, by digest.
        by_digest: dict[str, str] = {}
        for source in sorted(sources.values()):
            by_digest.setdefault(source_digest(source), source)
        # The egress sidecar's image, where a service is granted egress: one more import.
        sidecars = sorted(sidecar_images(admitted))
        for source in sidecars:
            by_digest.setdefault(source_digest(source), source)
        for digest, source in sorted(by_digest.items()):
            needs.append(
                _Need(import_prefix(digest), "import", {"source": source}, [digest], source=source)
            )
        await self._resolve(spec, needs, refresh=refresh)
        by_key: dict[str, StoredImage] = {}
        for need in needs:
            if need.artifact is None:
                continue
            repository = str(need.artifact["repository"])
            for key, image in need.artifact["images"].items():
                by_key[key] = StoredImage(
                    store=f"{self.registry.host}/{repository}",
                    artifact_id=str(need.artifact["artifact_id"]),
                    manifest_digest=image["digest"],
                    config_digest=image.get("config_digest")
                    or await self.registry.config_digest(
                        repository, image["digest"], self.platform
                    ),
                )
        images: dict[str, str] = {}
        stored: dict[str, StoredImage] = {}
        for name in spec.compose.services:
            key = (
                unit.services[name]
                if unit is not None and name in unit.services
                else source_digest(sources[name])
            )
            stored[name] = by_key[key]
            images[name] = f"{by_key[key].store}@{by_key[key].manifest_digest}"
        sidecar = by_key[source_digest(sidecars[0])] if sidecars else None
        return PreparedEnvironment(
            spec=spec,
            admitted=admitted,
            platform=self.platform,
            images=images,
            no_new_privileges=self.policy.no_new_privileges,
            sidecar_image=(
                f"{sidecar.store}@{sidecar.manifest_digest}" if sidecar is not None else None
            ),
            recipes=dict(unit.services) if unit is not None else {},
            stored=stored,
            stored_sidecar=sidecar,
        )

    async def _resolve(self, spec: EnvironmentSpec, needs: list[_Need], *, refresh: bool) -> None:
        """Find or produce a published artifact for every need. Under `refresh`, the build unit's
        result must differ from the artifact its hint named when this request began, however the
        request gets there (its own build, or another driver's that it waited for)."""
        stale: dict[str, str] = {}
        if refresh:
            for need in needs:
                if need.origin == "build":
                    current = await published_artifact(self.records, need.prefix)
                    if current is not None:
                        stale[need.prefix] = current["artifact_id"]
        deadline = anyio.current_time() + self.wait_s
        async with Markers(self.records, self.owner, self.work_deadline) as markers:
            while True:
                if not await self._todo(needs, stale):
                    return
                async with self.capacity.hold(self.build_shape) as allocation:
                    # Again: the wait for capacity may have been long.
                    todo = await self._todo(needs, stale)
                    if not todo:
                        return
                    mine = [need for need in todo if await markers.take(need.prefix)]
                    if mine:
                        try:
                            await self._produce(spec, mine, allocation)
                        finally:
                            for need in mine:
                                with anyio.CancelScope(shield=True):
                                    with contextlib.suppress(Exception):
                                        await markers.release(need.prefix)
                        continue
                if anyio.current_time() >= deadline:
                    raise ArtifactError(
                        f"another driver has held the build of {todo[0].prefix} for over "
                        f"{int(self.wait_s)}s; its marker expires with its work deadline"
                    )
                self.report(f"waiting for another driver's build of {todo[0].prefix}")
                await anyio.sleep(self.poll_s)

    async def _todo(self, needs: list[_Need], stale: dict[str, str]) -> list[_Need]:
        """The needs still without a published artifact (a stale one doesn't count)."""
        for need in needs:
            if need.artifact is None:
                found = await published_artifact(self.records, need.prefix)
                if found is not None and found["artifact_id"] != stale.get(need.prefix):
                    # Using an artifact keeps it from reclamation for the cache TTL; one that
                    # can no longer be acquired is a cache miss.
                    need.artifact = await touch_artifact(self.records, found["artifact_id"])
        return [need for need in needs if need.artifact is None]

    async def _produce(
        self, spec: EnvironmentSpec, mine: list[_Need], allocation: Allocation
    ) -> None:
        """Build or import `mine` on one build lease, then publish each (see the module
        docstring). On failure, marks the artifacts this run created failed."""
        try:
            for need in mine:
                need.artifact_id, record = new_artifact(
                    need.origin, self.work_deadline, self.owner, **need.identity
                )
                if not await self.records.create(artifact_key(need.artifact_id), record):
                    raise ArtifactError(f"artifact {need.artifact_id} already exists")
                await self.registry.create_repository(need.artifact_id)
            async with self.build_hosts(allocation) as host:
                if host.platform != self.platform:
                    raise ArtifactError(
                        f"the build host is {host.platform}, not the {self.platform} these images "
                        "are for"
                    )
                if any(need.origin == "build" for need in mine):
                    self.report("building")
                    await host.build(spec)
                for need in mine:
                    repository = _repository(need)
                    auth = await self.registry.push_auth(repository)
                    for index, key in enumerate(need.keys):
                        tag = owner_tag(need.artifact_id, index)
                        target = f"{self.registry.host}/{repository}:{tag}"
                        if need.origin == "build":
                            await host.push(key, target, auth)
                        else:
                            await host.copy(need.source, target, auth)
            for need in mine:
                await self._publish(need)
        except BaseException as exc:
            with anyio.CancelScope(shield=True):
                await self._fail(mine, exc)
            raise

    async def _publish(self, need: _Need) -> None:
        repository = _repository(need)
        images: dict[str, Any] = {}
        for index, key in enumerate(need.keys):
            tag = owner_tag(need.artifact_id, index)
            digest = await self.registry.digest_of(repository, tag)
            if digest is None:
                raise ArtifactError(f"{repository}:{tag} was pushed but ECR doesn't have it")
            if need.origin == "import" and digest != key:
                raise ArtifactError(
                    f"the import of {need.source} arrived as {digest}, not {key}: refusing it"
                )
            images[key] = {
                "digest": digest,
                "config_digest": await self.registry.config_digest(
                    repository, digest, self.platform
                ),
                "platform": self.platform,
                "owner_tag": tag,
            }
        await self.registry.lock(repository)
        now = datetime.now(UTC).isoformat(timespec="seconds")
        published = await self.records.change(
            artifact_key(need.artifact_id),
            {WRITING},
            {
                "state": PUBLISHED,
                "images": images,
                "published_at": now,
                "last_acquired_at": now,
                "references": [],
            },
        )
        if published is None:
            raise ArtifactError(
                f"artifact {need.artifact_id} ran past its deadline and was failed before it "
                "could be published"
            )
        need.artifact = published
        await point_hint(self.records, need.prefix, need.artifact_id)
        self.report(f"published {need.origin} artifact {need.artifact_id}")

    async def _fail(self, mine: list[_Need], exc: BaseException) -> None:
        for need in mine:
            if need.artifact_id and need.artifact is None:
                with contextlib.suppress(Exception):
                    await self.records.change(
                        artifact_key(need.artifact_id),
                        {WRITING},
                        {
                            "state": FAILED,
                            "failed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                            "reason": f"{type(exc).__name__}: {exc}"[:500],
                        },
                    )


def _repository(need: _Need) -> str:
    return repository_name(need.artifact_id)


# --- build hosts on EC2 -----------------------------------------------------------------------


@dataclass
class LeasedBuildHost:
    """A build lease's daemon (builds and pushes through the driver's CLI) and the host itself
    (imports run there, registry to registry)."""

    host: Ec2HostLease
    connection: DockerConnection
    provider: DockerProvider
    platform: str
    push_timeout_s: float = 1800.0

    async def build(self, spec: EnvironmentSpec) -> None:
        await self.provider.build(spec)

    async def push(self, local: str, target: str, auth: RegistryAuth) -> None:
        await self.connection.check(["tag", local, target], timeout_s=60.0)
        await self.connection.check(
            ["push", "--quiet", target], timeout_s=self.push_timeout_s, registry_auth=auth
        )

    async def copy(self, source: str, target: str, auth: RegistryAuth) -> None:
        """`docker buildx imagetools create` on the host: a registry-to-registry copy that keeps
        the source's manifest (an index stays an index). The credentials reach the host on the
        command's stdin, into a configuration removed when it ends."""
        import base64

        token = base64.b64encode(f"{auth.username}:{auth.password}".encode()).decode()
        config = json.dumps({"auths": {auth.registry: {"auth": token}}}).encode()
        script = (
            'd=$(mktemp -d) && chmod 700 "$d" && cat > "$d/config.json" && '
            # Without --prefer-index=false a single manifest is wrapped in a new index, whose
            # digest is not the source's.
            'DOCKER_CONFIG="$d" docker buildx imagetools create --prefer-index=false '
            f"--tag {target} {source}; "
            's=$?; rm -rf "$d"; exit $s'
        )
        result = await self.host.run(
            ["sh", "-c", script], timeout_s=self.push_timeout_s, input=config
        )
        if result.exit_code != 0:
            raise ArtifactError(f"copying {source} to {target} failed: {result.stderr[-2000:]}")


def ec2_build_hosts(
    session: "boto3.Session",
    stack: StackInfo,
    *,
    instance_type: str,
    image_id: str,
    policy: ProviderPolicy,
    deadline_s: float = 2 * 3600.0,
    owner: str = "behaviors",
    driver_timeout_s: float | None = DEFAULT_DRIVER_TIMEOUT_S,
) -> BuildHosts:
    """Build hosts as `BUILD` leases from the host image."""

    @contextlib.asynccontextmanager
    async def lease(allocation: Allocation) -> AsyncIterator[BuildHost]:
        config = HostConfig(
            HostProfile.BUILD,
            instance_type,
            image_id,
            deadline_s=deadline_s,
            owner=owner,
            driver_timeout_s=driver_timeout_s,
        )
        async with lease_host(session, stack, config, allocation=allocation) as host:
            async with host.docker_connection() as connection:
                platform = (
                    await connection.check(
                        ["version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"], timeout_s=60.0
                    )
                ).strip()
                yield LeasedBuildHost(
                    host, connection, DockerProvider(policy=policy, connection=connection), platform
                )

    return lease


async def coordinator(
    session: "boto3.Session",
    stack: StackInfo,
    *,
    region: str,
    build_push_role: str,
    build_instance_type: str,
    pull_role: str = "",
    build_image_id: str,
    policy: ProviderPolicy,
    capacity: CapacityRegistry,
    owner: str = "behaviors",
    report: Callable[[str], None] = lambda _: None,
    driver_timeout_s: float | None = DEFAULT_DRIVER_TIMEOUT_S,
) -> ImageCoordinator:
    """An `ImageCoordinator` for the installation, after checking it supports the registry path.
    `session` should already act as the driver role."""
    from behaviors.rollouts.agents.ec2 import aws

    await check_installation(
        session, stack, HostProfile.BUILD, minimum_version=names.REGISTRY_VERSION
    )
    build_shape = await instance_shape(session, build_instance_type)
    return ImageCoordinator(
        registry=Registry(session, stack, region, build_push_role, pull_role),
        records=Records(aws.client(session, "s3"), stack.records_bucket),
        build_hosts=ec2_build_hosts(
            session,
            stack,
            instance_type=build_instance_type,
            image_id=build_image_id,
            policy=policy,
            owner=owner,
            driver_timeout_s=driver_timeout_s,
        ),
        capacity=capacity,
        build_shape=build_shape,
        platform=build_shape.platform,
        policy=policy,
        owner=owner,
        report=report,
    )
