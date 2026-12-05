"""What a start runs, resolved once: the spec, the grants it was admitted with, and an immutable
image reference for every service and sidecar.

A provider's `prepare` produces one and its `start` runs exactly that, without building or
resolving anything again. A retry, fork or template started from the same record therefore runs
the same images even if a recipe was rebuilt in the meantime.

Where a provider keeps the images in a store of its own (an OCI image layout on a Modal Volume, a
registry repository), the record also names each service's stored copy (`StoredImage`): the
store, the artifact holding it, its manifest digest (to find it) and its config digest (to check
it). On a daemon whose image store is the classic one, as under userns-remap, a loaded or pulled
image's ID is its config digest, so the host checks the ID it gets against that digest; on the
containerd store the image is named by its manifest digest. A record names the image it runs
consistently with its stored copy: by the config digest, or by a reference whose digest is the
manifest digest.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import cast

from behaviors.rollouts.agents.containers.errors import ContainerError
from behaviors.rollouts.agents.containers.policy import AdmittedService
from behaviors.rollouts.agents.containers.spec import (
    EgressAllow,
    EgressFull,
    EgressPolicy,
    EnvironmentSpec,
)
from behaviors.types.provider_tool import ProviderToolFamily

# A registry digest (`repo@sha256:...`) or an image that exists on one daemon only, by its ID
# (`sha256:...`). Tags are not immutable, so they don't qualify.
_IMMUTABLE_REFERENCE = re.compile(r"(?:[^@\s]+@)?sha256:[0-9a-f]{64}")


_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def is_immutable_reference(reference: str) -> bool:
    return _IMMUTABLE_REFERENCE.fullmatch(reference) is not None


# The name the egress sidecar's stored copy goes by wherever stored images are listed by name
# beside the services' (a spec can't name a service with the `egress-` prefix).
STORED_SIDECAR = "egress-sidecar"


@dataclass(frozen=True)
class StoredImage:
    """A service's image (or the egress sidecar's) as a provider's store keeps it.

    Attributes:
        store: Where the copy is kept, as the provider names it: a registry repository
            (`registry/repository`) or a Modal Volume (`modal-volume:<name>`).
        artifact_id: The artifact holding the copy: the unit the store keeps, pins and reclaims,
            holding every image of one build.
        manifest_digest: The digest of the image's manifest in the store, which finds it there.
        config_digest: The digest of its config, which is the image ID on a classic-store daemon
            and is checked against the ID a host reports after loading or pulling it.
    """

    store: str
    artifact_id: str
    manifest_digest: str
    config_digest: str

    def __post_init__(self) -> None:
        if not self.store or not self.artifact_id:
            raise ContainerError("a stored image needs its store and artifact")
        for name in ("manifest_digest", "config_digest"):
            if _DIGEST.match(getattr(self, name)) is None:
                raise ContainerError(
                    f"a stored image's {name} must be a sha256 digest, not {getattr(self, name)!r}"
                )

    def runs_as(self, reference: str) -> bool:
        """Whether `reference` names this copy: its config digest (the image ID on a classic
        store), or any reference by its manifest digest."""
        return reference == self.config_digest or reference.endswith("@" + self.manifest_digest)

    def to_json(self) -> dict[str, str]:
        return {
            "store": self.store,
            "artifact_id": self.artifact_id,
            "manifest_digest": self.manifest_digest,
            "config_digest": self.config_digest,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, object]) -> "StoredImage":
        return cls(
            store=str(data["store"]),
            artifact_id=str(data["artifact_id"]),
            manifest_digest=str(data["manifest_digest"]),
            config_digest=str(data["config_digest"]),
        )


@dataclass(frozen=True)
class PreparedEnvironment:
    """A spec with every image it runs resolved, and every setting that shapes how it runs.

    Everything that changes the workload's behaviour is here, fixed at preparation: the images
    and the execution settings the provider's policy resolved. A start may choose only how it
    reaches the environment (the daemon connection, the project name, where the proxy is
    served, timeouts). The record is immutable throughout: mappings are copied into read-only
    ones at construction, and the spec's own data is read-only.

    Attributes:
        spec: The spec; its `environment_id` identifies it.
        admitted: The grants admission produced for each service.
        platform: The daemon platform the images were resolved for (e.g. `linux/amd64`).
        images: The immutable reference each service runs.
        no_new_privileges: Whether workload containers and sidecars run with `no-new-privileges`.
        sidecar_image: The egress sidecar's immutable reference, or None when no service has one.
        recipes: The recipe (build identity) behind each built or layered service's image.
        stored: Each service's stored copy, where the provider keeps one: either for every
            service or for none (a local daemon keeps no copy).
        stored_sidecar: The egress sidecar's stored copy: present exactly when there are stored
            copies and a sidecar image.
    """

    spec: EnvironmentSpec
    admitted: Mapping[str, AdmittedService]
    platform: str
    images: Mapping[str, str]
    no_new_privileges: bool = True
    sidecar_image: str | None = None
    recipes: Mapping[str, str] = field(default_factory=dict[str, str])
    stored: Mapping[str, StoredImage] = field(default_factory=dict[str, StoredImage])
    stored_sidecar: StoredImage | None = None

    def __post_init__(self) -> None:
        for name in ("admitted", "images", "recipes", "stored"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))
        services = set(self.spec.compose.services)
        if set(self.images) != services:
            raise ContainerError(
                f"a prepared environment needs an image for exactly the spec's services "
                f"{sorted(services)}, got {sorted(self.images)}"
            )
        if set(self.admitted) != services:
            raise ContainerError(
                f"a prepared environment needs grants for exactly the spec's services "
                f"{sorted(services)}, got {sorted(self.admitted)}"
            )
        mutable = [
            f"{name}={reference}"
            for name, reference in sorted(self.images.items())
            if not is_immutable_reference(reference)
        ]
        if self.sidecar_image is not None and not is_immutable_reference(self.sidecar_image):
            mutable.append(f"the sidecar's {self.sidecar_image}")
        if mutable:
            raise ContainerError(
                f"prepared image references must be digests or image IDs, not {', '.join(mutable)}"
            )
        if self.stored and set(self.stored) != services:
            raise ContainerError(
                f"a prepared environment names a stored copy for every service "
                f"{sorted(services)} or for none, got {sorted(self.stored)}"
            )
        inconsistent = [
            f"{name}={self.images[name]}"
            for name, stored in sorted(self.stored.items())
            if not stored.runs_as(self.images[name])
        ]
        if inconsistent:
            raise ContainerError(
                "a service must run its stored copy, by its config digest or its manifest "
                f"digest: {', '.join(inconsistent)}"
            )
        if self.sidecar_image is None and any(
            grant.egress is not None for grant in self.admitted.values()
        ):
            raise ContainerError(
                "a service has egress, so the prepared environment needs a sidecar image"
            )
        needs_stored_sidecar = bool(self.stored) and self.sidecar_image is not None
        if needs_stored_sidecar != (self.stored_sidecar is not None):
            raise ContainerError(
                "a prepared environment names a stored copy of its sidecar exactly when it has "
                "stored copies and a sidecar image"
            )
        if self.stored_sidecar is not None and not self.stored_sidecar.runs_as(
            cast(str, self.sidecar_image)
        ):
            raise ContainerError(
                f"the sidecar must run its stored copy, by its config digest or its manifest "
                f"digest, not {self.sidecar_image}"
            )

    def stored_by_name(self) -> Mapping[str, StoredImage]:
        """Every stored copy the environment runs: each service's by its name, and the
        sidecar's as `STORED_SIDECAR`. Empty when the provider keeps no copies."""
        if self.stored_sidecar is None:
            return self.stored
        return MappingProxyType({**self.stored, STORED_SIDECAR: self.stored_sidecar})


MANIFEST_VERSION = 1


def to_manifest(prepared: PreparedEnvironment) -> dict[str, object]:
    """Everything a prepared environment records except the spec's files (stored alongside), as
    JSON data: restoring it with `from_manifest` gives back exactly this environment, without
    admitting or resolving the spec again. `stored` and `stored_sidecar` are written only when
    there are stored copies."""
    manifest: dict[str, object] = {
        "version": MANIFEST_VERSION,
        "environment_id": prepared.spec.environment_id,
        "platform": prepared.platform,
        "images": dict(prepared.images),
        "recipes": dict(prepared.recipes),
        "no_new_privileges": prepared.no_new_privileges,
        "sidecar_image": prepared.sidecar_image,
        "admitted": {
            name: {
                "cpus": grant.cpus,
                "memory_mb": grant.memory_mb,
                "egress": _egress_data(grant.egress),
            }
            for name, grant in prepared.admitted.items()
        },
    }
    if prepared.stored:
        manifest["stored"] = {name: stored.to_json() for name, stored in prepared.stored.items()}
    if prepared.stored_sidecar is not None:
        manifest["stored_sidecar"] = prepared.stored_sidecar.to_json()
    return manifest


def from_manifest(spec: EnvironmentSpec, data: Mapping[str, object]) -> PreparedEnvironment:
    """The prepared environment `to_manifest` recorded, for `spec` (whose files must be the ones
    it was prepared from)."""
    if data.get("version") != MANIFEST_VERSION:
        raise ContainerError(f"unsupported prepared-environment manifest {data.get('version')!r}")
    if data.get("environment_id") != spec.environment_id:
        raise ContainerError("the manifest was recorded for a different spec")
    admitted_data = cast(Mapping[str, Mapping[str, object]], data["admitted"])
    sidecar = data.get("sidecar_image")
    stored_sidecar = cast(Mapping[str, object] | None, data.get("stored_sidecar"))
    return PreparedEnvironment(
        spec=spec,
        admitted={
            name: AdmittedService(
                cpus=float(cast(float, grant["cpus"])),
                memory_mb=int(cast(int, grant["memory_mb"])),
                egress=_egress_from(grant.get("egress")),
            )
            for name, grant in admitted_data.items()
        },
        platform=str(data["platform"]),
        images=dict(cast(Mapping[str, str], data["images"])),
        no_new_privileges=bool(data["no_new_privileges"]),
        sidecar_image=str(sidecar) if sidecar is not None else None,
        recipes=dict(cast(Mapping[str, str], data.get("recipes", {}))),
        stored={
            name: StoredImage.from_json(stored)
            for name, stored in cast(
                Mapping[str, Mapping[str, object]], data.get("stored", {})
            ).items()
        },
        stored_sidecar=StoredImage.from_json(stored_sidecar) if stored_sidecar else None,
    )


def _egress_data(egress: EgressPolicy | None) -> dict[str, object] | None:
    if egress is None:
        return None
    if isinstance(egress, EgressFull):
        return {"kind": "full"}
    return {
        "kind": "allow",
        "allow": list(egress.allow),
        "provider_tools": sorted(egress.provider_tools),
    }


def _egress_from(data: object) -> EgressPolicy | None:
    if data is None:
        return None
    fields = cast(Mapping[str, object], data)
    if fields.get("kind") == "full":
        return EgressFull()
    return EgressAllow(
        allow=tuple(cast(list[str], fields.get("allow", []))),
        provider_tools=frozenset(cast(list[ProviderToolFamily], fields.get("provider_tools", []))),
    )
