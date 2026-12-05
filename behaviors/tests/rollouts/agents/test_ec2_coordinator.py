"""Preparing specs through ECR, against stand-ins for the registry, the records bucket and the
build host: artifacts are built or imported once and reused, published only after their images
are read back (an import only if its digest matches), locked against writes, and failed (never
published) when their writer fails or runs out of time."""

import contextlib
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import anyio
import pytest
from botocore.exceptions import ClientError

from behaviors.rollouts.agents.containers.compose_cli import RegistryAuth
from behaviors.rollouts.agents.containers.egress import EGRESS_SIDECAR_IMAGE
from behaviors.rollouts.agents.containers.policy import ProviderPolicy
from behaviors.rollouts.agents.containers.spec import EnvironmentSpec
from behaviors.rollouts.agents.ec2 import artifacts, janitor, names
from behaviors.rollouts.agents.ec2.artifacts import ArtifactError, Records, Registry
from behaviors.rollouts.agents.ec2.capacity import Allocation, CapacityRegistry, InstanceShape
from behaviors.rollouts.agents.ec2.coordinator import ImageCoordinator
from behaviors.rollouts.agents.ec2.lease import StackInfo

from .env_specs import DOCKERFILE, PINNED_POSTGRES, compose_spec
from .fake_s3 import FakeS3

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
PUSH_ROLE = "arn:aws:iam::111122223333:role/build-push"
HOST = "111122223333.dkr.ecr.us-west-2.amazonaws.com"
POSTGRES_DIGEST = PINNED_POSTGRES.split("@", 1)[1]


def _error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "ECR")


class FakeEcr:
    """Repositories with tags, policies and tag immutability. A push is refused once the
    repository's policy denies writes to everyone (a lock), or to the pusher."""

    def __init__(self) -> None:
        self.repositories: dict[str, dict[str, Any]] = {}

    def create_repository(self, repositoryName: str, **kwargs: Any) -> None:
        if repositoryName in self.repositories:
            raise _error("RepositoryAlreadyExistsException")
        self.repositories[repositoryName] = {
            "tags": {t["Key"]: t["Value"] for t in kwargs.get("tags", [])},
            "immutable": kwargs.get("imageTagMutability") == "IMMUTABLE",
            "policy": None,
            "images": {},
        }

    def set_repository_policy(self, repositoryName: str, policyText: str) -> None:
        self.repositories[repositoryName]["policy"] = json.loads(policyText)

    def describe_images(self, repositoryName: str, imageIds: list[dict[str, str]]) -> Any:
        images = self.repositories[repositoryName]["images"]
        tag = imageIds[0]["imageTag"]
        if tag not in images:
            raise _error("ImageNotFoundException")
        return {"imageDetails": [{"imageDigest": images[tag]}]}

    def push(self, target: str, digest: str, pusher: str) -> None:
        repository, _, tag = target.removeprefix(f"{HOST}/").rpartition(":")
        found = self.repositories[repository]
        (statement,) = found["policy"]["Statement"]
        allowed = statement.get("Condition", {}).get("ArnNotEquals", {}).get("aws:PrincipalArn")
        if allowed != pusher:
            raise _error("AccessDeniedException")
        if found["immutable"] and tag in found["images"]:
            raise _error("ImageTagAlreadyExistsException")
        found["images"][tag] = digest

    def locked(self, repository: str) -> bool:
        (statement,) = self.repositories[repository]["policy"]["Statement"]
        return "Condition" not in statement


class _Session:
    def __init__(self, ecr: FakeEcr) -> None:
        self.ecr = ecr

    def client(self, service: str) -> Any:
        assert service == "ecr"
        return self.ecr


class FakeBuildHost:
    """Builds give each recipe a digest derived from it; imports arrive as the source digest,
    unless `tamper`ed. `fail_build` makes the build fail."""

    platform = "linux/amd64"

    def __init__(self, ecr: FakeEcr) -> None:
        self.ecr = ecr
        self.builds = 0
        self.copies = 0
        self.fail_build = False
        self.tamper = False

    async def build(self, spec: EnvironmentSpec) -> None:
        self.builds += 1
        if self.fail_build:
            raise RuntimeError("the build failed")

    async def push(self, local: str, target: str, auth: RegistryAuth) -> None:
        digest = "sha256:" + hashlib.sha256(local.encode()).hexdigest()
        self.ecr.push(target, digest, auth.username)

    async def copy(self, source: str, target: str, auth: RegistryAuth) -> None:
        self.copies += 1
        digest = "sha256:" + "ee" * 32 if self.tamper else source.split("@", 1)[1]
        self.ecr.push(target, digest, auth.username)


def _config_of(digest: str) -> str:
    """The config digest the fake registry reports for a manifest."""
    return "sha256:" + hashlib.sha256(f"config of {digest}".encode()).hexdigest()


class _Driver:
    def __init__(self, s3: FakeS3 | None = None, ecr: FakeEcr | None = None) -> None:
        self.s3 = s3 or FakeS3()
        self.ecr = ecr or FakeEcr()
        self.host = FakeBuildHost(self.ecr)
        self.leases = 0
        self.config_reads = 0
        self.reservations: list[Allocation] = []

    def coordinator(self, monkeypatch: pytest.MonkeyPatch, **options: Any) -> ImageCoordinator:
        async def push_auth(registry: Registry, repository: str) -> RegistryAuth:
            return RegistryAuth(HOST, PUSH_ROLE, "token")  # the "username" stands for who pushes

        monkeypatch.setattr(Registry, "push_auth", push_auth)

        async def config_digest(
            registry: Registry, repository: str, digest: str, platform: str
        ) -> str:
            self.config_reads += 1
            return _config_of(digest)

        monkeypatch.setattr(Registry, "config_digest", config_digest)

        @contextlib.asynccontextmanager
        async def build_hosts(allocation: Allocation) -> AsyncIterator[FakeBuildHost]:
            self.leases += 1
            self.reservations.append(allocation)
            yield self.host

        session: Any = _Session(self.ecr)
        s3: Any = self.s3
        return ImageCoordinator(
            registry=Registry(session, STACK, "us-west-2", PUSH_ROLE),
            records=Records(s3, "records"),
            build_hosts=build_hosts,
            capacity=options.pop(
                "capacity", CapacityRegistry(max_vcpus=64, min_launch_interval_s=0.0)
            ),
            build_shape=InstanceShape("m7i.xlarge", 4, 16384),
            policy=ProviderPolicy(),
            poll_s=0.0,
            **options,
        )

    def records(self, prefix: str) -> dict[str, dict[str, Any]]:
        return {
            key: json.loads(body)
            for key, (body, _, _) in self.s3.objects.items()
            if key.startswith(prefix)
        }


def _spec() -> EnvironmentSpec:
    """A built service (its context its own directory, as real specs have it: a context of the
    tree's root would include compose.yaml) and a pinned one (an import)."""
    return compose_spec(
        f"""
services:
  agent:
    build: {{context: app}}
    command: ["sleep", "infinity"]
    network_mode: none
  db:
    image: {PINNED_POSTGRES}
    network_mode: none
""",
        {"app/Dockerfile": DOCKERFILE.encode()},
    )


pytestmark = pytest.mark.anyio


async def test_a_spec_is_built_and_imported_once_then_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()
    spec = _spec()
    prepared = await driver.coordinator(monkeypatch).prepare(spec)
    assert prepared.images["db"] == f"{HOST}/{_repository_of(driver, 'import')}@{POSTGRES_DIGEST}"
    assert prepared.images["agent"].startswith(f"{HOST}/{names.ARTIFACT_REPOSITORY_PREFIX}/")
    assert set(prepared.recipes) == {"agent"} and prepared.platform == "linux/amd64"
    records = driver.records(names.ARTIFACT_RECORDS_PREFIX)
    assert sorted(r["state"] for r in records.values()) == ["published", "published"]
    assert all(driver.ecr.locked(r["repository"]) for r in records.values()), "locked"
    assert (driver.host.builds, driver.host.copies, driver.leases) == (1, 1, 1)
    again = await driver.coordinator(monkeypatch).prepare(spec)
    assert again.images == prepared.images
    assert (driver.host.builds, driver.host.copies, driver.leases) == (1, 1, 1), "reused"


def _repository_of(driver: _Driver, origin: str) -> str:
    (record,) = [
        r for r in driver.records(names.ARTIFACT_RECORDS_PREFIX).values() if r["origin"] == origin
    ]
    return record["repository"]


async def test_an_import_whose_digest_differs_from_its_source_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()
    driver.host.tamper = True
    with pytest.raises(ArtifactError, match="refusing it"):
        await driver.coordinator(monkeypatch).prepare(_spec())
    records = driver.records(names.ARTIFACT_RECORDS_PREFIX)
    # The build published first; the import failed, so nothing points at it.
    assert sorted(r["state"] for r in records.values()) == ["failed", "published"]
    assert not driver.records(artifacts.import_prefix(POSTGRES_DIGEST) + "current")


async def test_a_failed_build_fails_its_artifacts_and_points_no_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()
    driver.host.fail_build = True
    with pytest.raises(RuntimeError, match="the build failed"):
        await driver.coordinator(monkeypatch).prepare(_spec())
    records = driver.records(names.ARTIFACT_RECORDS_PREFIX)
    assert records and all(r["state"] == "failed" for r in records.values())
    assert not [key for key in driver.s3.objects if key.endswith("current.json")]
    assert not [key for key in driver.s3.objects if key.endswith("building.json")], "released"


async def test_a_writer_the_janitor_failed_cannot_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The writer stalls past writing_until; the janitor fails its artifacts first, so its
    publication (a conditional write on the same records) loses."""
    driver = _Driver()

    async def stall_then_build(spec: EnvironmentSpec) -> None:
        settings: Any = _JanitorSettings()
        janitor.fail_stale_writers(
            driver.s3,  # type: ignore[arg-type]
            settings,
            datetime.now(UTC) + timedelta(days=1),
            janitor.Scan("stale_writers"),
        )

    driver.host.build = stall_then_build  # type: ignore[method-assign]
    with pytest.raises(ArtifactError, match="ran past its deadline"):
        await driver.coordinator(monkeypatch).prepare(_spec())
    records = driver.records(names.ARTIFACT_RECORDS_PREFIX)
    assert all(r["state"] == "failed" for r in records.values())


class _JanitorSettings:
    artifacts_prefix = names.ARTIFACT_RECORDS_PREFIX

    class images:
        bucket = "records"


async def test_a_build_another_driver_holds_is_waited_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two drivers, one unit: the second finds the marker held, waits, and uses the first's
    artifact when its hint appears."""
    first = _Driver()
    spec = _spec()
    await first.coordinator(monkeypatch).prepare(spec)
    second = _Driver(s3=first.s3, ecr=first.ecr)
    unit = artifacts.build_unit(spec, "linux/amd64")
    assert unit is not None
    hint_key = artifacts.unit_prefix(unit.unit_id) + "current.json"
    hint = first.s3.objects.pop(hint_key)  # as if the first driver were still building
    marker = artifacts.unit_prefix(unit.unit_id) + "building.json"
    first.s3.put_object(
        Bucket="records",
        Key=marker,
        Body=json.dumps({"owner": "first", "expires_at": "2099-01-01T00:00:00+00:00"}).encode(),
    )
    polls = 0
    real_sleep = __import__("anyio").sleep

    async def sleep(seconds: float) -> None:
        nonlocal polls
        polls += 1
        first.s3.objects[hint_key] = hint  # the first driver publishes meanwhile
        await real_sleep(0)

    monkeypatch.setattr("behaviors.rollouts.agents.ec2.coordinator.anyio.sleep", sleep)
    prepared = await second.coordinator(monkeypatch).prepare(spec)
    assert polls >= 1 and second.leases == 0 and second.host.builds == 0
    assert prepared.images["agent"].startswith(f"{HOST}/")


async def test_refresh_rebuilds_the_unit_but_keeps_imports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()
    spec = _spec()
    first = await driver.coordinator(monkeypatch).prepare(spec)
    second = await driver.coordinator(monkeypatch).prepare(spec, refresh=True)
    assert (driver.host.builds, driver.host.copies) == (2, 1)
    assert second.images["db"] == first.images["db"]
    assert second.images["agent"] != first.images["agent"], "a new artifact's repository"


async def test_a_locked_repository_refuses_further_pushes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()
    await driver.coordinator(monkeypatch).prepare(_spec())
    repository = _repository_of(driver, "build")
    with pytest.raises(ClientError, match="AccessDenied"):
        driver.ecr.push(f"{HOST}/{repository}:extra", "sha256:" + "00" * 32, PUSH_ROLE)


def test_the_janitor_fails_only_writers_past_their_deadline() -> None:
    s3 = FakeS3()
    now = datetime(2026, 10, 15, tzinfo=UTC)
    for name, state, until in (
        ("stale", "writing", now - timedelta(minutes=1)),
        ("busy", "writing", now + timedelta(hours=1)),
        ("done", "published", now - timedelta(days=1)),
    ):
        record = {"state": state, "writing_until": until.isoformat()}
        s3.put_object(
            Bucket="records",
            Key=f"{names.ARTIFACT_RECORDS_PREFIX}{name}.json",
            Body=json.dumps(record).encode(),
        )
    settings: Any = _JanitorSettings()
    scan = janitor.Scan("stale_writers")
    failed = janitor.fail_stale_writers(
        s3,  # type: ignore[arg-type]
        settings,
        now,
        scan,
    )
    assert failed == [f"{names.ARTIFACT_RECORDS_PREFIX}stale.json"] and scan.failures == []
    states = {k: json.loads(b)["state"] for k, (b, _, _) in s3.objects.items()}
    assert states == {
        f"{names.ARTIFACT_RECORDS_PREFIX}stale.json": "failed",
        f"{names.ARTIFACT_RECORDS_PREFIX}busy.json": "writing",
        f"{names.ARTIFACT_RECORDS_PREFIX}done.json": "published",
    }


def test_build_units_are_keyed_by_recipes_not_service_names() -> None:
    spec = _spec()
    renamed = compose_spec(
        f"""
services:
  worker:
    build: {{context: app}}
    command: ["sleep", "infinity"]
    network_mode: none
  database:
    image: {PINNED_POSTGRES}
    network_mode: none
""",
        {"app/Dockerfile": DOCKERFILE.encode()},
    )
    one = artifacts.build_unit(spec, "linux/amd64")
    two = artifacts.build_unit(renamed, "linux/amd64")
    assert one is not None and two is not None and one.unit_id == two.unit_id
    other = artifacts.build_unit(spec, "linux/arm64")
    assert other is not None and other.unit_id != one.unit_id
    assert artifacts.imports(spec) == {"db": PINNED_POSTGRES}


# --- markers, refresh, and the real copy command -----------------------------------------------


def _records(s3: FakeS3) -> Records:
    store: Any = s3
    return Records(store, "records")


async def test_releasing_a_marker_another_driver_took_over_leaves_theirs() -> None:
    """Ours expired and another driver took it over; our release must not delete theirs."""
    s3 = FakeS3()
    records = _records(s3)
    async with artifacts.Markers(records, "first", timedelta(seconds=-1)) as first:
        assert await first.take("units/u/")  # already expired
        async with artifacts.Markers(records, "second", timedelta(hours=1)) as second:
            assert await second.take("units/u/")  # takes the expired marker over
            await first.release("units/u/")
            marker = json.loads(s3.objects["units/u/building.json"][0])
            assert marker["owner"] == "second", "the successor's marker survives"
    assert "units/u/building.json" not in s3.objects, "and goes when its holder releases it"


async def test_a_failure_while_acquiring_markers_leaves_none_held() -> None:
    s3 = FakeS3()
    calls = 0

    def fail_the_second(key: str, body: bytes) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("lost the network")

    s3.before_put = fail_the_second
    with pytest.raises(RuntimeError):
        async with artifacts.Markers(_records(s3), "me", timedelta(hours=1)) as markers:
            await markers.take("units/a/")
            await markers.take("units/b/")
    assert not [key for key in s3.objects if key.endswith("building.json")]


async def test_refresh_never_accepts_the_artifact_it_started_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refresh while another driver holds the unit's marker: the old hint keeps it waiting; a new
    artifact that driver publishes satisfies it."""
    driver = _Driver()
    spec = _spec()
    first = await driver.coordinator(monkeypatch).prepare(spec)
    unit = artifacts.build_unit(spec, "linux/amd64")
    assert unit is not None
    prefix = artifacts.unit_prefix(unit.unit_id)
    driver.s3.put_object(
        Bucket="records",
        Key=prefix + "building.json",
        Body=json.dumps({"owner": "other", "expires_at": "2099-01-01T00:00:00+00:00"}).encode(),
    )
    polls = 0
    real_sleep = __import__("anyio").sleep
    newer = "f" * 20

    async def sleep(seconds: float) -> None:
        nonlocal polls
        polls += 1
        if polls == 3:  # the other driver publishes a new artifact
            old_hint = json.loads(driver.s3.objects[prefix + "current.json"][0])
            old = json.loads(driver.s3.objects[artifacts.artifact_key(old_hint["artifact_id"])][0])
            driver.s3.put_object(
                Bucket="records",
                Key=artifacts.artifact_key(newer),
                Body=json.dumps({**old, "artifact_id": newer}).encode(),
            )
            driver.s3.put_object(
                Bucket="records",
                Key=prefix + "current.json",
                Body=json.dumps({"artifact_id": newer}).encode(),
            )
        await real_sleep(0)

    monkeypatch.setattr("behaviors.rollouts.agents.ec2.coordinator.anyio.sleep", sleep)
    refreshed = await driver.coordinator(monkeypatch).prepare(spec, refresh=True)
    assert polls == 3 and driver.host.builds == 1, "waited out the old hint, built nothing"
    assert refreshed.images["agent"] == first.images["agent"]  # same digest, newer artifact
    assert json.loads(driver.s3.objects[prefix + "current.json"][0])["artifact_id"] == newer


async def test_the_copy_keeps_single_manifests_and_passes_the_token_only_on_stdin() -> None:
    """The real copy command: without --prefer-index=false, imagetools wraps a single manifest in
    a new index, whose digest isn't the source's."""
    from behaviors.rollouts.agents.containers.interfaces import ExecResult
    from behaviors.rollouts.agents.ec2.coordinator import LeasedBuildHost

    calls: list[tuple[Any, bytes | None]] = []

    class _Host:
        async def run(
            self, command: Any, *, timeout_s: float = 300.0, input: bytes | None = None
        ) -> ExecResult:
            calls.append((command, input))
            return ExecResult("", "", 0)

    host: Any = _Host()
    build_host = LeasedBuildHost(host, connection=Any, provider=Any, platform="linux/amd64")  # type: ignore[arg-type]
    await build_host.copy(
        "busybox@sha256:" + "ab" * 32, f"{HOST}/repo:a-1-0", RegistryAuth(HOST, "AWS", "s3cret")
    )
    ((command, stdin),) = calls
    script = command[-1]
    assert "--prefer-index=false" in script and "s3cret" not in script
    assert stdin is not None and HOST in stdin.decode()


async def test_a_marker_write_that_lands_after_cancellation_is_still_cleaned_up() -> None:
    """The write is in flight when the request is cancelled and commits afterwards; cleanup must
    wait for it rather than finding nothing and leaving it for its three-hour expiry."""
    import threading

    import anyio

    s3 = FakeS3()
    landed = threading.Event()

    def slow(key: str, body: bytes) -> None:
        if key.endswith("building.json"):
            landed.wait(5)

    s3.before_put = slow
    threading.Timer(0.4, landed.set).start()
    with anyio.move_on_after(0.1):  # cancelled while the write is in flight
        async with artifacts.Markers(_records(s3), "me", timedelta(hours=1)) as markers:
            await markers.take("units/a/")
    await anyio.sleep(0.6)  # long after the write landed
    assert landed.is_set() and "units/a/building.json" not in s3.objects


async def test_a_write_refused_only_by_its_own_retry_keeps_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first PUT succeeded but its reply was lost; botocore's retry is refused by the record
    that PUT created. That is not another writer winning."""
    s3 = FakeS3()
    real_put = s3.put_object
    retried = False

    def put_then_refuse_the_retry(**kwargs: Any) -> Any:
        nonlocal retried
        result = real_put(**kwargs)
        if "IfNoneMatch" in kwargs and not retried:
            retried = True
            raise ClientError({"Error": {"Code": "PreconditionFailed", "Message": "x"}}, "Put")
        return result

    monkeypatch.setattr(s3, "put_object", put_then_refuse_the_retry)
    async with artifacts.Markers(_records(s3), "me", timedelta(hours=1)) as markers:
        assert await markers.take("units/a/")
    assert "units/a/building.json" not in s3.objects, "ours, so released"


async def test_two_references_to_one_digest_are_one_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()
    digest = PINNED_POSTGRES.split("@", 1)[1]
    spec = compose_spec(
        f"""
services:
  one:
    image: postgres@{digest}
    network_mode: none
  two:
    image: docker.io/library/postgres@{digest}
    network_mode: none
"""
    )
    prepared = await driver.coordinator(monkeypatch).prepare(spec)
    assert prepared.images["one"] == prepared.images["two"]
    assert driver.host.copies == 1
    assert not [key for key in driver.s3.objects if key.endswith("building.json")]


async def test_taking_a_marker_twice_keeps_the_first_acquisition() -> None:
    s3 = FakeS3()
    async with artifacts.Markers(_records(s3), "me", timedelta(hours=1)) as markers:
        assert await markers.take("units/a/")
        assert await markers.take("units/a/")
    assert "units/a/building.json" not in s3.objects, "still ours, so released"


# --- host capacity ----------------------------------------------------------------------------


async def test_a_build_waiting_for_host_capacity_holds_no_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hold comes before the building marker, so a build queued behind other hosts doesn't
    run down a marker's work deadline (another driver could otherwise take it over)."""
    driver = _Driver()
    capacity = CapacityRegistry(max_vcpus=4, min_launch_interval_s=0.0)
    coordinator = driver.coordinator(monkeypatch, capacity=capacity)
    release = anyio.Event()
    held = anyio.Event()

    async def runtime_host() -> None:
        async with capacity.hold(InstanceShape("m7i.xlarge", 4, 16384)):
            held.set()
            await release.wait()

    async with anyio.create_task_group() as group:
        group.start_soon(runtime_host)
        await held.wait()
        group.start_soon(coordinator.prepare, _spec())
        await anyio.sleep(0.1)
        markers = [key for key in driver.s3.objects if key.endswith("building.json")]
        assert markers == [] and driver.leases == 0, "queued for capacity, holding nothing"
        release.set()
    assert driver.leases == 1
    assert driver.reservations[0].shape.vcpus == 4, "the build lease ran under the build's hold"


async def test_a_published_spec_takes_no_host_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver()
    await driver.coordinator(monkeypatch).prepare(_spec())
    full = CapacityRegistry(max_vcpus=4, min_launch_interval_s=0.0)
    async with full.hold(InstanceShape("m7i.xlarge", 4, 16384)):
        with anyio.fail_after(1):
            await driver.coordinator(monkeypatch, capacity=full).prepare(_spec())


async def test_a_build_published_while_waiting_for_capacity_is_not_built_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()
    capacity = CapacityRegistry(max_vcpus=4, min_launch_interval_s=0.0)
    other = driver.coordinator(monkeypatch)  # another driver, with capacity of its own
    waiting = driver.coordinator(monkeypatch, capacity=capacity)
    release = anyio.Event()
    held = anyio.Event()

    async def runtime_host() -> None:
        async with capacity.hold(InstanceShape("m7i.xlarge", 4, 16384)):
            held.set()
            await release.wait()

    async with anyio.create_task_group() as group:
        group.start_soon(runtime_host)
        await held.wait()
        group.start_soon(waiting.prepare, _spec())
        await anyio.sleep(0.05)
        await other.prepare(_spec())
        release.set()
    assert driver.leases == 1, "the waiting driver found the other's artifacts once admitted"


def test_pull_credentials_are_split_so_each_session_policy_fits_sts_limits() -> None:
    registry = Registry(cast(Any, None), STACK, "us-west-2", PUSH_ROLE, "pull-role")
    repositories = [artifacts.repository_name(f"{n:020x}") for n in range(60)]
    groups = registry._policy_groups(  # pyright: ignore[reportPrivateUsage]
        repositories,
        artifacts._PULL_ACTIONS,  # pyright: ignore[reportPrivateUsage]
    )
    assert len(groups) > 1
    assert sorted(r for group in groups for r in group) == sorted(repositories)
    for group in groups:
        policy = registry._session_policy(  # pyright: ignore[reportPrivateUsage]
            group,
            artifacts._PULL_ACTIONS,  # pyright: ignore[reportPrivateUsage]
        )
        assert len(policy) <= 2048


async def test_pull_auth_mints_one_token_per_group(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = Registry(cast(Any, None), STACK, "us-west-2", PUSH_ROLE, "pull-role")
    minted: list[list[str]] = []

    async def scoped_auth(
        self: Registry, role: str, repositories: Any, actions: Any, purpose: str
    ) -> RegistryAuth:
        minted.append(list(repositories))
        return RegistryAuth(HOST, "AWS", f"token-{len(minted)}")

    monkeypatch.setattr(Registry, "_scoped_auth", scoped_auth)
    repositories = [artifacts.repository_name(f"{n:020x}") for n in range(60)]
    credentials = await registry.pull_auth(repositories)
    assert set(credentials) == set(repositories)
    assert len(minted) > 1, "60 repositories don't fit one session policy"
    for group in minted:
        assert {credentials[r].password for r in group} == {credentials[group[0]].password}


# --- what pins need from preparation -------------------------------------------------------------


async def test_a_prepared_environment_names_the_stored_copy_behind_each_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()
    prepared = await driver.coordinator(monkeypatch).prepare(_spec())
    records = driver.records(names.ARTIFACT_RECORDS_PREFIX)
    by_id = {record["artifact_id"]: record for record in records.values()}
    assert set(prepared.stored) == {"agent", "db"}
    assert by_id[prepared.stored["agent"].artifact_id]["origin"] == "build"
    assert by_id[prepared.stored["db"].artifact_id]["origin"] == "import"
    for name, stored in prepared.stored.items():
        assert prepared.images[name] == f"{stored.store}@{stored.manifest_digest}"
        record = by_id[stored.artifact_id]
        assert stored.store == f"{HOST}/{record['repository']}"
        image = next(i for i in record["images"].values() if i["digest"] == stored.manifest_digest)
        assert stored.config_digest == image["config_digest"] == _config_of(image["digest"])
    for record in by_id.values():
        assert record["last_acquired_at"] == record["published_at"]
        assert record["references"] == []


async def test_the_sidecar_of_a_service_with_egress_is_imported_like_any_pinned_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()
    spec = compose_spec(
        f"services:\n  db:\n    image: {PINNED_POSTGRES}\n    x-egress: {{allow: [pypi.org]}}\n"
    )
    policy = ProviderPolicy(egress_ceiling=frozenset({"pypi.org"}))
    coordinator = driver.coordinator(monkeypatch)
    coordinator.policy = policy
    prepared = await coordinator.prepare(spec)
    sidecar = prepared.stored_sidecar
    assert sidecar is not None and sidecar.manifest_digest == EGRESS_SIDECAR_IMAGE.split("@")[1]
    assert prepared.sidecar_image == f"{sidecar.store}@{sidecar.manifest_digest}"
    assert sidecar.artifact_id != prepared.stored["db"].artifact_id, "an import of its own"
    assert driver.host.copies == 2
    records = driver.records(names.ARTIFACT_RECORDS_PREFIX)
    assert sorted(record["origin"] for record in records.values()) == ["import", "import"]
    again = driver.coordinator(monkeypatch)
    again.policy = policy
    assert await again.prepare(spec) == prepared
    assert driver.host.copies == 2, "reused"
    without = await driver.coordinator(monkeypatch).prepare(
        compose_spec(f"services:\n  db:\n    image: {PINNED_POSTGRES}\n    network_mode: none\n")
    )
    assert without.sidecar_image is None and without.stored_sidecar is None


async def test_an_artifact_published_without_config_digests_gets_them_from_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()
    first = await driver.coordinator(monkeypatch).prepare(_spec())
    reads = driver.config_reads
    key = artifacts.artifact_key(first.stored["agent"].artifact_id)
    record = json.loads(driver.s3.objects[key][0])
    for image in record["images"].values():
        del image["config_digest"]
    driver.s3.objects[key] = (json.dumps(record).encode(), '"r"', driver.s3.objects[key][2])
    again = await driver.coordinator(monkeypatch).prepare(_spec())
    assert again == first
    assert driver.config_reads == reads + 1, "read for the one image that lacked it"


async def test_reusing_an_artifact_refreshes_its_last_use_at_most_hourly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()
    prepared = await driver.coordinator(monkeypatch).prepare(_spec())
    key = artifacts.artifact_key(prepared.stored["agent"].artifact_id)
    body, etag, _ = driver.s3.objects[key]
    await driver.coordinator(monkeypatch).prepare(_spec())
    assert driver.s3.objects[key][1] == etag, "used within the hour: no write"
    stale = json.loads(body)
    stale["last_acquired_at"] = "2026-01-01T00:00:00+00:00"
    driver.s3.objects[key] = (json.dumps(stale).encode(), '"old"', driver.s3.objects[key][2])
    await driver.coordinator(monkeypatch).prepare(_spec())
    touched = json.loads(driver.s3.objects[key][0])
    assert touched["last_acquired_at"] > "2026-10-01", "refreshed"


async def test_a_hint_naming_an_artifact_no_longer_published_is_a_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()
    first = await driver.coordinator(monkeypatch).prepare(_spec())
    key = artifacts.artifact_key(first.stored["agent"].artifact_id)
    record = json.loads(driver.s3.objects[key][0])
    record["state"] = "reclaiming"
    driver.s3.objects[key] = (json.dumps(record).encode(), '"r"', driver.s3.objects[key][2])
    again = await driver.coordinator(monkeypatch).prepare(_spec())
    assert again.stored["agent"].artifact_id != first.stored["agent"].artifact_id, "rebuilt"
    assert again.stored["db"] == first.stored["db"], "the import was still published"
