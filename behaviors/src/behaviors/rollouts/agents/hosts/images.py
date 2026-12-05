"""The image step: how a prepared environment's images get onto a fresh host.

A fresh host starts with an empty Docker, and a runtime host may have no route to a registry, so
every provider needs an answer. An `ImageStep` gives it in three parts, which the hosted provider
(`provider.py`) calls in order: `prepare` makes the spec's images durable and resolves them,
`boot_image` says which machine image a runtime host boots from, and `load` puts the images on
the booted host's daemon.

`SnapshotImages`, here, works on any provider whose hosts can be snapshotted: it prepares the
environment on a build host with an open network and snapshots that host's disk, so a runtime
host boots with every image already in its Docker store and needs no network at all. A step that
pulls or loads images after boot does it in `load`.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol, cast

from behaviors.rollouts.agents.containers.compose_cli import DockerConnection
from behaviors.rollouts.agents.containers.docker import DockerProvider
from behaviors.rollouts.agents.containers.errors import ContainerError
from behaviors.rollouts.agents.containers.policy import AdmittedService, ProviderPolicy, admit
from behaviors.rollouts.agents.containers.prepared import (
    PreparedEnvironment,
    from_manifest,
    to_manifest,
)
from behaviors.rollouts.agents.containers.spec import EnvironmentSpec
from behaviors.rollouts.agents.hosts.admission import check_request
from behaviors.rollouts.agents.hosts.interfaces import HostImage, HostProvider, HostRequest

# A snapshot this close to its expiry is prepared again, so a run that starts from it doesn't
# find it gone.
_EXPIRY_MARGIN = timedelta(hours=1)


class ImageStep(Protocol):
    """How one provider's hosts get an environment's images."""

    @property
    def policy(self) -> ProviderPolicy:
        """The provider policy specs are admitted under."""
        ...

    async def prepare(self, spec: EnvironmentSpec) -> PreparedEnvironment:
        """Make every image the spec runs durable and resolve each to an immutable reference.
        A spec prepared before is not built again."""
        ...

    async def boot_image(self, prepared: PreparedEnvironment) -> HostImage | None:
        """The machine image a runtime host for `prepared` boots from, or None for the
        provider's base image. Raises `ContainerError` when `prepared` is not this step's."""
        ...

    async def load(self, connection: DockerConnection, prepared: PreparedEnvironment) -> None:
        """Put `prepared`'s images on the daemon behind `connection`, where booting didn't."""
        ...


@dataclass(frozen=True)
class SnapshotRecord:
    """A prepared environment and the machine image whose Docker store holds its images."""

    image: HostImage
    manifest: Mapping[str, object]

    def to_json(self) -> str:
        expires_at = self.image.expires_at
        return json.dumps(
            {
                "provider": self.image.provider,
                "reference": self.image.reference,
                "expires_at": expires_at.isoformat() if expires_at is not None else None,
                "manifest": dict(self.manifest),
            }
        )

    @classmethod
    def from_json(cls, text: str) -> "SnapshotRecord":
        data = cast(dict[str, object], json.loads(text))
        expires_at = data.get("expires_at")
        return cls(
            image=HostImage(
                provider=str(data["provider"]),
                reference=str(data["reference"]),
                expires_at=(
                    datetime.fromisoformat(expires_at) if isinstance(expires_at, str) else None
                ),
            ),
            manifest=cast(Mapping[str, object], data["manifest"]),
        )


class SnapshotIndex(Protocol):
    """Where snapshot records are kept, by key. One shared by every driver makes a spec prepared
    by any of them start without a rebuild on all of them."""

    async def get(self, key: str) -> SnapshotRecord | None: ...

    async def put(self, key: str, record: SnapshotRecord) -> None: ...


@dataclass
class InMemorySnapshotIndex:
    """An index that lasts as long as the process."""

    records: dict[str, SnapshotRecord] = field(default_factory=dict[str, SnapshotRecord])

    async def get(self, key: str) -> SnapshotRecord | None:
        return self.records.get(key)

    async def put(self, key: str, record: SnapshotRecord) -> None:
        self.records[key] = record


def snapshot_key(
    provider: str,
    spec: EnvironmentSpec,
    admitted: Mapping[str, AdmittedService],
    *,
    no_new_privileges: bool,
) -> str:
    """Identifies what a snapshot was prepared from: the provider, the spec's files, and the
    grants (egress included) and execution settings the policy gave it. A change to any of them
    is a new key."""
    grants = {
        name: [grant.cpus, grant.memory_mb, repr(grant.egress)] for name, grant in admitted.items()
    }
    identity = json.dumps(
        [provider, spec.environment_id, grants, no_new_privileges], sort_keys=True
    )
    return hashlib.sha256(identity.encode()).hexdigest()


@dataclass(frozen=True)
class SnapshotImages:
    """The snapshot path: build on a host with an open network, then boot runtime hosts from a
    snapshot of it.

    Attributes:
        hosts: The provider; its hosts must support `snapshot`.
        build: The build host to obtain. Its network must let the build reach its sources.
        policy: The provider policy specs are admitted under.
        index: Where records are kept (default: this process only).
        keep_s: How long the provider keeps each snapshot (None: until removed).
        build_timeout_s: Budget for one `docker build` on the build host.
        pull_timeout_s: Budget for one `docker pull` there.
    """

    hosts: HostProvider
    build: HostRequest
    policy: ProviderPolicy = ProviderPolicy()
    index: SnapshotIndex = field(default_factory=InMemorySnapshotIndex)
    keep_s: float | None = 30 * 24 * 3600.0
    build_timeout_s: float = 1800.0
    pull_timeout_s: float = 600.0

    def _key(self, spec: EnvironmentSpec, admitted: Mapping[str, AdmittedService]) -> str:
        return snapshot_key(
            self.hosts.limits.provider,
            spec,
            admitted,
            no_new_privileges=self.policy.no_new_privileges,
        )

    async def _record(self, key: str) -> SnapshotRecord | None:
        record = await self.index.get(key)
        if record is None:
            return None
        expires_at = record.image.expires_at
        if expires_at is not None and expires_at - _EXPIRY_MARGIN <= datetime.now(UTC):
            return None
        return record

    async def prepare(self, spec: EnvironmentSpec) -> PreparedEnvironment:
        admitted = admit(spec, self.policy)  # a spec the policy refuses obtains nothing
        if not self.hosts.limits.snapshots:
            raise ContainerError(f"{self.hosts.limits.provider} hosts can't be snapshotted")
        check_request(self.hosts.limits, self.build)
        key = self._key(spec, admitted)
        record = await self._record(key)
        if record is not None:
            return from_manifest(spec, record.manifest)
        async with self.hosts.host(self.build) as host:
            async with host.docker_connection() as connection:
                builder = DockerProvider(
                    policy=self.policy,
                    build_timeout_s=self.build_timeout_s,
                    pull_timeout_s=self.pull_timeout_s,
                    connection=connection,
                )
                prepared = await builder.prepare(spec)
            image = await host.snapshot(keep_s=self.keep_s)
        await self.index.put(key, SnapshotRecord(image, to_manifest(prepared)))
        return prepared

    async def boot_image(self, prepared: PreparedEnvironment) -> HostImage | None:
        record = await self._record(self._key(prepared.spec, prepared.admitted))
        if record is None or dict(record.manifest) != to_manifest(prepared):
            raise ContainerError(
                "no snapshot holds this prepared environment's images (it was prepared "
                "elsewhere, or its snapshot expired); prepare it with this provider"
            )
        return record.image

    async def load(self, connection: DockerConnection, prepared: PreparedEnvironment) -> None:
        """Nothing: the host booted with the images in its store."""
