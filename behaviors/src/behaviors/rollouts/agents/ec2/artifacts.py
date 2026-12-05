"""Registry artifacts: what a spec's images are stored as in ECR, and the records that track them.

Identities:

* A spec's **build unit** is the set of its recipes that need building (built or layered
  services), with the platform and build policy. It is the cache key: everything built together
  on one build host is only as trustworthy as every recipe that ran there, so a built artifact
  is reused only by a spec whose build unit is identical.
* An **import** is a pinned `image:` (with no layer) copied into ECR, keyed by its source
  digest, and verified: the copy's manifest digest must equal the source's. Imports run no build
  code, so they are shared across specs.
* An **artifact** is the stored output of one build of a build unit or one import: a record,
  `artifacts/<id>.json`, and its own repository, `behaviors/artifacts/<id>`, in which each image
  carries a tag unique to the artifact (its ownership tag). Consumers reference images by digest.

Records live in the installation's records bucket and change only by conditional writes, so
every decision that must be atomic is a write to one key. An artifact is `writing` until its
writer publishes it (`published`, after reading its images back from ECR and locking the
repository against writes) or fails it; the janitor fails a writer that runs past
`writing_until`, and the two transitions compete for the same record, so a stalled writer can't
publish late. A **hint** (`units/<unit>/current.json`, `imports/<digest>/current.json`) names the
artifact to try first; it keeps nothing alive. A **building marker** (`.../building.json`, with
an expiry) lets one driver build a unit while others wait for its hint.
"""

import base64
import contextlib
import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import anyio

from behaviors.rollouts.agents.containers.build_policy import (
    BUILD_POLICY_VERSION,
    DOCKERFILE_FRONTEND,
)
from behaviors.rollouts.agents.containers.compose_cli import RegistryAuth
from behaviors.rollouts.agents.containers.docker import service_images
from behaviors.rollouts.agents.containers.spec import EnvironmentSpec
from behaviors.rollouts.agents.ec2 import aws, janitor, names
from behaviors.rollouts.agents.ec2.janitor import error_code
from behaviors.rollouts.agents.ec2.lease import LeaseError, StackInfo

if TYPE_CHECKING:
    import boto3
    from mypy_boto3_ecr import ECRClient
    from mypy_boto3_s3 import S3Client

WRITING = "writing"
PUBLISHED = "published"
FAILED = "failed"

# The writes a repository's policy controls. While an artifact is being written only the build
# push role may make them; once published, nobody may.
_WRITE_ACTIONS = [
    "ecr:PutImage",
    "ecr:InitiateLayerUpload",
    "ecr:UploadLayerPart",
    "ecr:CompleteLayerUpload",
]
_PUSH_SESSION_S = 3600
# STS's limit on a session policy's plain text.
_SESSION_POLICY_LIMIT = 2048
_PULL_ACTIONS = [
    "ecr:BatchCheckLayerAvailability",
    "ecr:BatchGetImage",
    "ecr:GetDownloadUrlForLayer",
]


class ArtifactError(LeaseError):
    """An artifact could not be built, imported, published or used."""


# --- identities --------------------------------------------------------------------------------


@dataclass(frozen=True)
class BuildUnit:
    """The recipes a spec needs built, and which service runs which.

    Attributes:
        unit_id: The cache key (a hash of the sorted recipes, platform and build policy).
        services: Each built or layered service's recipe (its local, content-addressed tag).
    """

    unit_id: str
    services: Mapping[str, str]

    @property
    def recipes(self) -> list[str]:
        return sorted(set(self.services.values()))


def build_unit(spec: EnvironmentSpec, platform: str) -> BuildUnit | None:
    """The spec's build unit on `platform`, or None if it builds nothing."""
    final = service_images(spec, platform)
    services = {
        name: final[name]
        for name, service in spec.compose.services.items()
        if service.build is not None or service.layer is not None
    }
    if not services:
        return None
    digest = hashlib.sha256()
    for part in (*sorted(set(services.values())), platform, str(BUILD_POLICY_VERSION)):
        digest.update(part.encode())
        digest.update(b"\0")
    digest.update(DOCKERFILE_FRONTEND.encode())
    return BuildUnit(digest.hexdigest(), services)


def imports(spec: EnvironmentSpec) -> dict[str, str]:
    """Each service that runs a pinned `image:` as it is (no layer): its source reference."""
    return {
        name: service.image
        for name, service in spec.compose.services.items()
        if service.build is None and service.layer is None and service.image is not None
    }


def source_digest(reference: str) -> str:
    """The `sha256:...` digest a pinned reference names."""
    _, _, digest = reference.partition("@")
    if not digest.startswith("sha256:"):
        raise ArtifactError(f"{reference} is not pinned by digest")
    return digest


# --- records ------------------------------------------------------------------------------------


def artifact_key(artifact_id: str) -> str:
    return f"{names.ARTIFACT_RECORDS_PREFIX}{artifact_id}.json"


def unit_prefix(unit_id: str) -> str:
    return f"units/{unit_id}/"


def import_prefix(digest: str) -> str:
    return f"imports/{digest.removeprefix('sha256:')}/"


@dataclass(frozen=True)
class Records:
    """The installation's records bucket, with the conditional writes artifacts need."""

    s3: "S3Client"
    bucket: str

    async def read(self, key: str) -> janitor.StoredRecord | None:
        return await aws.call(janitor.read_record, self.s3, self, key)

    async def create(self, key: str, data: Mapping[str, Any]) -> bool:
        """Write a record that must not exist yet; True if this write made it (resolved by
        reading back, `janitor.create_record`). The write settles before a cancellation takes
        effect, so its outcome is never unknown to whoever cleans up."""
        return await aws.call_settled(janitor.create_record, self.s3, self, key, data)

    async def replace(self, key: str, etag: str, data: Mapping[str, Any]) -> bool:
        """Overwrite a record only if it is still the version with `etag`; True if this write
        made it (`janitor.replace_record`)."""
        return await aws.call_settled(janitor.replace_record, self.s3, self, key, etag, data)

    async def update(self, key: str, transform: janitor.Transform) -> dict[str, Any] | None:
        """`janitor.update_record`, settled before a cancellation takes effect."""
        return await aws.call_settled(janitor.update_record, self.s3, self, key, transform)

    async def change(
        self, key: str, sources: set[str], changes: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """See `janitor.change_record`."""
        return await aws.call_settled(janitor.change_record, self.s3, self, key, sources, changes)

    async def put_bytes(self, key: str, body: bytes) -> None:
        """An unconditional write of a blob (a pin's spec archive or manifest), settled."""
        await aws.call_settled(self.s3.put_object, Bucket=self.bucket, Key=key, Body=body)

    async def get_bytes(self, key: str) -> bytes | None:
        """A blob's contents, or None if there is none."""

        def get() -> bytes | None:
            try:
                found = self.s3.get_object(Bucket=self.bucket, Key=key)
            except Exception as exc:
                if error_code(exc) in ("NoSuchKey", "404"):
                    return None
                raise
            return found["Body"].read()

        return await aws.call(get)

    async def keys(self, prefix: str) -> list[str]:
        return await aws.call(janitor.list_keys, self.s3, self.bucket, prefix)

    async def delete_if(self, key: str, etag: str) -> bool:
        """Delete a record only if it is still the version with `etag` (`janitor.delete_record`)."""
        return await aws.call_settled(janitor.delete_record, self.s3, self, key, etag)


def new_artifact(
    origin: str, writing_for: timedelta, owner: str, **identity: str
) -> tuple[str, dict[str, Any]]:
    """A new artifact's ID and its `writing` record. `identity` is the unit ID or the source."""
    artifact_id = uuid.uuid4().hex[:20]
    now = datetime.now(UTC)
    record: dict[str, Any] = {
        "artifact_id": artifact_id,
        "origin": origin,
        "repository": repository_name(artifact_id),
        "state": WRITING,
        "created_at": now.isoformat(timespec="seconds"),
        "writing_until": (now + writing_for).isoformat(timespec="seconds"),
        "owner": owner,
        "images": {},
        **identity,
    }
    return artifact_id, record


async def published_artifact(records: Records, prefix: str) -> dict[str, Any] | None:
    """The artifact the hint under `prefix` names, if it is published (a stale hint, naming an
    artifact that failed or no longer exists, is a cache miss)."""
    hint = await records.read(prefix + "current.json")
    if hint is None:
        return None
    found = await records.read(artifact_key(str(hint.data.get("artifact_id", ""))))
    if found is None or found.data.get("state") != PUBLISHED:
        return None
    return dict(found.data)


# How stale `last_acquired_at` may be before a use refreshes it: often enough that the cache TTL
# (days) protects everything in use, rarely enough that a burst of uses converges on one write.
TOUCH_INTERVAL = timedelta(hours=1)


async def touch_artifact(records: Records, artifact_id: str) -> dict[str, Any] | None:
    """Record a use of a published artifact (`last_acquired_at`, refreshed at most every
    `TOUCH_INTERVAL`); None if it is no longer published, which the user treats as a miss."""
    now = datetime.now(UTC)

    def touch(data: Mapping[str, Any]) -> Mapping[str, Any] | None:
        if data.get("state") != PUBLISHED:
            return None
        last = parse_time(data.get("last_acquired_at"))
        if last is not None and now - last < TOUCH_INTERVAL:
            return data
        return {**data, "last_acquired_at": now.isoformat(timespec="seconds")}

    return await records.update(artifact_key(artifact_id), touch)


def parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


async def point_hint(records: Records, prefix: str, artifact_id: str) -> None:
    """Point the hint under `prefix` at `artifact_id`; losing to a concurrent update is fine."""
    key = prefix + "current.json"
    current = await records.read(key)
    data = {"artifact_id": artifact_id}
    if current is None:
        await records.create(key, data)
    else:
        await records.replace(key, current.etag, data)


class Markers:
    """The building markers one request holds, released however the request ends.

    Each acquisition writes a unique ID and is registered here before its write is sent, so a
    write whose reply was lost, or a cancellation during acquisition, is still cleaned up. Release
    deletes a marker only while it is still this acquisition's, by a delete conditional on that
    version's ETag: an expired marker another driver has taken over is never deleted.

    Use as `async with Markers(...) as markers:`."""

    def __init__(self, records: Records, owner: str, holding_for: timedelta) -> None:
        self.records = records
        self.owner = owner
        self.holding_for = holding_for
        self._held: dict[str, str] = {}  # key -> our acquisition ID

    async def __aenter__(self) -> "Markers":
        return self

    async def __aexit__(self, *exc: object) -> None:
        with anyio.CancelScope(shield=True):
            for key in list(self._held):
                with contextlib.suppress(Exception):
                    await self._release(key)

    async def take(self, prefix: str) -> bool:
        """Take the building marker under `prefix`; False if someone else holds it and it hasn't
        expired. An expired marker is taken over, conditionally on it being unchanged."""
        key = prefix + "building.json"
        if key in self._held:  # already ours: a second take keeps the first acquisition
            return True
        acquisition = uuid.uuid4().hex
        data = {
            "owner": self.owner,
            "acquisition": acquisition,
            "expires_at": (datetime.now(UTC) + self.holding_for).isoformat(timespec="seconds"),
        }
        self._held[key] = acquisition  # cleanup ownership starts before the write is sent
        if await self.records.create(key, data):
            return True
        held = await self.records.read(key)
        if held is not None:
            raw_expiry = str(held.data.get("expires_at", "1970-01-01T00:00:00+00:00"))
            if datetime.now(UTC) >= datetime.fromisoformat(raw_expiry) and (
                await self.records.replace(key, held.etag, data)
            ):
                return True
        del self._held[key]
        if held is None:  # released between our attempt and the read: try once more
            return await self.take(prefix)
        return False

    async def release(self, prefix: str) -> None:
        await self._release(prefix + "building.json")

    async def _release(self, key: str) -> None:
        acquisition = self._held.pop(key, None)
        if acquisition is None:
            return
        found = await self.records.read(key)
        if found is not None and found.data.get("acquisition") == acquisition:
            await self.records.delete_if(key, found.etag)


# --- the registry -------------------------------------------------------------------------------


def repository_name(artifact_id: str) -> str:
    return f"{names.ARTIFACT_REPOSITORY_PREFIX}/{artifact_id}"


def owner_tag(artifact_id: str, index: int) -> str:
    return f"a-{artifact_id}-{index}"


def registry_host(stack: StackInfo, region: str) -> str:
    return stack.registry(region)


@dataclass(frozen=True)
class Registry:
    """ECR for one installation, as the driver."""

    session: "boto3.Session"
    stack: StackInfo
    region: str
    build_push_role: str
    pull_role: str = ""

    @property
    def ecr(self) -> "ECRClient":
        return aws.client(self.session, "ecr")

    @property
    def host(self) -> str:
        return registry_host(self.stack, self.region)

    def repository_arn(self, repository: str) -> str:
        return f"arn:aws:ecr:{self.region}:{self.stack.account}:repository/{repository}"

    async def create_repository(self, artifact_id: str) -> str:
        """The artifact's own repository: tags immutable, writable only by the build push role
        until it is published. Owned by tags from creation, so it can always be found."""
        repository = repository_name(artifact_id)
        try:
            await aws.call(
                self.ecr.create_repository,
                repositoryName=repository,
                imageTagMutability="IMMUTABLE",
                tags=[
                    {"Key": names.TAG_MANAGED, "Value": "true"},
                    {"Key": names.TAG_STACK, "Value": self.stack.stack},
                    {"Key": names.TAG_INSTALLATION, "Value": self.stack.installation_id},
                    {"Key": "behaviors:artifact", "Value": artifact_id},
                ],
            )
        except Exception as exc:
            if error_code(exc) != "RepositoryAlreadyExistsException":
                raise
        await self._set_policy(repository, writable_by=self.build_push_role)
        return repository

    async def lock(self, repository: str) -> None:
        """Deny every write to everyone, whatever tokens are still valid: a policy deny wins."""
        await self._set_policy(repository, writable_by=None)

    async def _set_policy(self, repository: str, *, writable_by: str | None) -> None:
        statement: dict[str, Any] = {
            "Sid": "Writes",
            "Effect": "Deny",
            "Principal": "*",
            "Action": _WRITE_ACTIONS,
        }
        if writable_by is not None:
            statement["Condition"] = {"ArnNotEquals": {"aws:PrincipalArn": writable_by}}
        await aws.call(
            self.ecr.set_repository_policy,
            repositoryName=repository,
            policyText=json.dumps({"Version": "2012-10-17", "Statement": [statement]}),
        )

    async def push_auth(self, repository: str) -> RegistryAuth:
        """Credentials that can push to `repository` and nothing else: a build-push-role session
        whose session policy names only that repository."""
        return await self._scoped_auth(
            self.build_push_role, [repository], [*_PULL_ACTIONS, *_WRITE_ACTIONS], "push"
        )

    async def pull_auth(self, repositories: Sequence[str]) -> dict[str, RegistryAuth]:
        """Credentials that can read `repositories` and nothing else, by repository: pull-role
        sessions whose session policies name only them. A session policy is limited in size, so
        a long list is split across several sessions."""
        if not self.pull_role:
            raise ArtifactError("this registry was set up without the installation's pull role")
        credentials: dict[str, RegistryAuth] = {}
        for group in self._policy_groups(repositories, _PULL_ACTIONS):
            auth = await self._scoped_auth(self.pull_role, group, _PULL_ACTIONS, "pull")
            credentials.update(dict.fromkeys(group, auth))
        return credentials

    def _session_policy(self, repositories: Sequence[str], actions: Sequence[str]) -> str:
        return json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {"Effect": "Allow", "Action": "ecr:GetAuthorizationToken", "Resource": "*"},
                    {
                        "Effect": "Allow",
                        "Action": list(actions),
                        "Resource": [self.repository_arn(r) for r in sorted(set(repositories))],
                    },
                ],
            },
            separators=(",", ":"),
        )

    def _policy_groups(
        self, repositories: Sequence[str], actions: Sequence[str]
    ) -> list[list[str]]:
        """`repositories` in groups whose session policies each fit STS's size limit."""
        groups: list[list[str]] = []
        for repository in sorted(set(repositories)):
            if groups and (
                len(self._session_policy([*groups[-1], repository], actions))
                <= _SESSION_POLICY_LIMIT
            ):
                groups[-1].append(repository)
                continue
            if len(self._session_policy([repository], actions)) > _SESSION_POLICY_LIMIT:
                raise ArtifactError(f"a session policy for {repository} alone is too large")
            groups.append([repository])
        return groups

    async def _scoped_session(
        self, role: str, repositories: Sequence[str], actions: Sequence[str], purpose: str
    ) -> "boto3.Session":
        import boto3

        sts: Any = aws.client(self.session, "sts")
        first = sorted(repositories)[0].rsplit("/", 1)[-1] if repositories else "none"
        assumed = await aws.call(
            sts.assume_role,
            RoleArn=role,
            RoleSessionName=f"behaviors-{purpose}-{first[:32]}",
            Policy=self._session_policy(repositories, actions),
            DurationSeconds=_PUSH_SESSION_S,
        )
        credentials = assumed["Credentials"]
        return boto3.Session(
            aws_access_key_id=credentials["AccessKeyId"],
            aws_secret_access_key=credentials["SecretAccessKey"],
            aws_session_token=credentials["SessionToken"],
            region_name=self.region,
        )

    async def _scoped_auth(
        self, role: str, repositories: Sequence[str], actions: Sequence[str], purpose: str
    ) -> RegistryAuth:
        scoped = await self._scoped_session(role, repositories, actions, purpose)
        ecr: Any = aws.client(scoped, "ecr")
        token = (await aws.call(ecr.get_authorization_token))["authorizationData"][0]
        username, _, password = (
            base64.b64decode(token["authorizationToken"]).decode().partition(":")
        )
        return RegistryAuth(self.host, username, password)

    async def config_digest(self, repository: str, digest: str, platform: str) -> str:
        """The config digest of the image `digest` names in `repository`, on `platform`: the
        image ID a host with Docker's classic store reports after pulling it. Read from ECR's
        own copy of the manifest, never from a builder's report, with a pull-role session that
        can read only `repository`. An index (an import keeps its source's) is resolved to its
        manifest for `platform`."""
        if not self.pull_role:
            raise ArtifactError("this registry was set up without the installation's pull role")
        scoped = await self._scoped_session(self.pull_role, [repository], _PULL_ACTIONS, "inspect")
        ecr: Any = aws.client(scoped, "ecr")
        manifest = await _manifest(ecr, repository, digest)
        if isinstance(manifest.get("manifests"), list):
            manifest = await _manifest(ecr, repository, platform_manifest(manifest, platform))
        config = manifest.get("config")
        found = config.get("digest") if isinstance(config, Mapping) else None
        if not isinstance(found, str) or not found.startswith("sha256:"):
            raise ArtifactError(f"{repository}@{digest} has no config digest")
        return found

    async def digest_of(self, repository: str, tag: str) -> str | None:
        """The manifest digest ECR holds under `tag` (read back, never taken from a builder's
        report), or None if there is none."""
        try:
            found = await aws.call(
                self.ecr.describe_images,
                repositoryName=repository,
                imageIds=[{"imageTag": tag}],
            )
        except Exception as exc:
            if error_code(exc) == "ImageNotFoundException":
                return None
            raise
        for detail in found.get("imageDetails", []):
            return detail.get("imageDigest")
        return None

    def reference(self, repository: str, digest: str) -> str:
        return f"{self.host}/{repository}@{digest}"


_MANIFEST_TYPES = [
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.oci.image.index.v1+json",
]


async def _manifest(ecr: Any, repository: str, digest: str) -> dict[str, Any]:
    """The manifest `digest` names, as ECR stores it, checked against the digest."""
    found = await aws.call(
        ecr.batch_get_image,
        repositoryName=repository,
        imageIds=[{"imageDigest": digest}],
        acceptedMediaTypes=_MANIFEST_TYPES,
    )
    for image in found.get("images", []):
        body = str(image.get("imageManifest", ""))
        if "sha256:" + hashlib.sha256(body.encode()).hexdigest() != digest:
            raise ArtifactError(f"ECR's manifest for {repository}@{digest} has another digest")
        return json.loads(body)
    raise ArtifactError(f"ECR has no manifest {repository}@{digest}: {found.get('failures')}")


def platform_manifest(index: Mapping[str, Any], platform: str) -> str:
    """The digest of the manifest an index lists for `platform` (`os/architecture[/variant]`)."""
    os_name, _, rest = platform.partition("/")
    architecture, _, variant = rest.partition("/")
    for entry in index.get("manifests", []):
        found = entry.get("platform", {})
        if (
            found.get("os") == os_name
            and found.get("architecture") == architecture
            and (not variant or found.get("variant") == variant)
        ):
            return str(entry["digest"])
    raise ArtifactError(f"the index lists no manifest for {platform}")
