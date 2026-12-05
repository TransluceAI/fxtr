"""The store-backed image step on Modal: images built once into the installation's store
(`store.py`), and runtime VMs booted from a snapshot of a VM that loaded them.

`StoreImages` implements `hosts.images.ImageStep`:

- `prepare` builds the spec on a VM with an open network and the store's Volume mounted
  read-write, with `DockerProvider.prepare` over the VM's daemon. It copies each service's image
  from the daemon into the artifact's OCI layout with `skopeo copy --format v2s2`: a Docker
  v2s2 manifest with gzip layers (the daemon's layers are uncompressed, so skopeo compresses
  them to fit the format) and the image's config byte for byte. A copy converted to an OCI
  manifest would get a rewritten config, without `HEALTHCHECK` or `SHELL`, and another ID; one
  made with `--preserve-digests` would keep uncompressed layers labelled as gzip, which only
  Docker's own loader accepts. It then checks every layer is gzip, adds Docker's
  `manifest.json` beside the layout so the directory loads as it is, and syncs the mount. Once
  every file reads back through the Volume's API, it reads each image's manifest and config
  digests from the layout there, checks each config digest is the ID the daemon built,
  publishes the artifact's record, and returns a prepared environment whose `stored` names the
  artifact and which runs each service by its config digest. The egress sidecar's image, when
  a service is granted egress, is stored in the same artifact under `STORED_SIDECAR`. A spec
  built before (the same
  `snapshot_key` as `SnapshotImages`) reuses its artifact, found through the Dict's `build/`
  entry: a lost entry costs a rebuild.
- Every prepare pins the artifact it returns for `hold_s` (`ModalStore.pin`: the pin first,
  then the record and the claim checked), and records a use. An artifact that can't be pinned is
  a miss, and the spec is built again.
- `boot_image` returns a snapshot of a VM whose Docker holds the stored images, cached in the
  Dict under the set of stored digests (`snapshot_cache_key`). On a miss it boots a VM with the
  network blocked and the Volume mounted read-only, streams each artifact's layout into
  `docker load`, checks that every image's ID is its recorded config digest (Docker itself
  checks every layer against the config), and snapshots the VM for no longer than the store's
  idle period. Running an artifact records a use of it.
- `load` does nothing: a runtime VM boots with the images in its store.

`copy_in` brings an environment prepared elsewhere into the store: one whose images are stored in
a registry (EC2's ECR) is copied, image by image, from the registry into a new artifact's layout
with `skopeo copy --format v2s2`, checked against the config digests recorded at the source, and
returned prepared for this store, so the same build runs on Modal without building again.
"""

import base64
import contextlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from behaviors.rollouts.agents.containers.compose_cli import DockerConnection, RegistryAuth
from behaviors.rollouts.agents.containers.docker import DockerProvider
from behaviors.rollouts.agents.containers.errors import ContainerError
from behaviors.rollouts.agents.containers.policy import ProviderPolicy, admit
from behaviors.rollouts.agents.containers.prepared import (
    STORED_SIDECAR,
    PreparedEnvironment,
    StoredImage,
    from_manifest,
    to_manifest,
)
from behaviors.rollouts.agents.containers.pysource import strip_python_source
from behaviors.rollouts.agents.containers.spec import EnvironmentSpec
from behaviors.rollouts.agents.driver_watch import DEFAULT_DRIVER_TIMEOUT_S
from behaviors.rollouts.agents.hosts.images import SnapshotRecord, snapshot_key
from behaviors.rollouts.agents.hosts.interfaces import HostImage
from behaviors.rollouts.agents.hosts.retention import PinError
from behaviors.rollouts.agents.modal_vm.hosts import PROVIDER, TAG_OWNER, TAG_ROLE
from behaviors.rollouts.agents.modal_vm.store import (
    LAYOUT_FILES,
    ArtifactRecord,
    ModalStore,
    artifact_dir,
    snapshot_cache_key,
)
from behaviors.rollouts.agents.modal_vm.vms import ModalVm, ModalVms

logger = logging.getLogger(__name__)

# Where the store's Volume is mounted in a build or load VM.
MOUNT = "/mnt/behaviors-store"
_EVERYWHERE = "0.0.0.0/0"
# A cached snapshot this close to its expiry is made again, so a run doesn't find it gone.
_EXPIRY_MARGIN = timedelta(hours=1)
# A use is recorded at most this often per artifact by one process.
_TOUCH_EVERY_S = 3600.0

# Run in the build VM on an artifact's layout directory: adds Docker's `manifest.json` (what
# `docker save` writes beside the OCI index, so the classic store can load the directory), and
# prints each image's digests by name and every file's size, for the driver to check.
_LAYOUT_SCRIPT = strip_python_source("""
import json, os, sys

root = sys.argv[1]
index = json.load(open(os.path.join(root, "index.json")))
images, entries = {}, []
GZIP = "application/vnd.docker.image.rootfs.diff.tar.gzip"
for descriptor in index["manifests"]:
    digest = descriptor["digest"]
    with open(os.path.join(root, "blobs", *digest.split(":"))) as handle:
        manifest = json.load(handle)
    blob = lambda d: "blobs/" + d.replace(":", "/")
    for layer in manifest["layers"]:
        with open(os.path.join(root, blob(layer["digest"])), "rb") as handle:
            magic = handle.read(2)
        if layer["mediaType"] != GZIP or magic != b"\\x1f\\x8b":
            sys.exit("layer " + layer["digest"] + " is not gzip: " + layer["mediaType"])
    entries.append({
        "Config": blob(manifest["config"]["digest"]),
        "RepoTags": [],
        "Layers": [blob(layer["digest"]) for layer in manifest["layers"]],
    })
    name = descriptor.get("annotations", {}).get("org.opencontainers.image.ref.name", "")
    images[name] = [digest, manifest["config"]["digest"]]
with open(os.path.join(root, "manifest.json"), "w") as handle:
    json.dump(entries, handle)
sizes = {}
for directory, _, files in os.walk(root):
    for file in files:
        path = os.path.join(directory, file)
        sizes[os.path.relpath(path, root)] = os.path.getsize(path)
print(json.dumps({"images": images, "sizes": sizes}))
""")


def _check(result: Any, what: str) -> str:
    if result.exit_code != 0:
        raise ContainerError(
            f"{what} failed with exit code {result.exit_code}: "
            f"{(result.stderr or result.stdout).strip()[-2000:]}"
        )
    return cast(str, result.stdout)


@dataclass(frozen=True)
class StoreImages:
    """The store-backed image step (see the module docstring).

    Attributes:
        vms: The Modal app build and load VMs belong to.
        store: The installation's store.
        policy: The provider policy specs are admitted under.
        build_cpus: The build VM's CPUs.
        build_memory_mb: Its memory.
        build_lifetime_s: How long a build VM may live.
        load_cpus: The CPUs of the VM that loads images for a snapshot.
        load_memory_mb: Its memory.
        hold_s: How long the pin each `prepare` takes keeps its artifact.
        owner: Recorded on VMs and pins.
        build_timeout_s: Budget for one `docker build`.
        pull_timeout_s: Budget for one `docker pull`.
        copy_timeout_s: Budget for copying one image into the store, and for loading an
            artifact.
        driver_timeout_s: How long a build or load VM outlives a driver it has stopped hearing
            from; None leaves it to `build_lifetime_s`.
    """

    vms: ModalVms
    store: ModalStore
    policy: ProviderPolicy = ProviderPolicy()
    build_cpus: float = 4
    build_memory_mb: int = 16384
    build_lifetime_s: float = 3600.0
    load_cpus: float = 2
    load_memory_mb: int = 8192
    hold_s: float = 24 * 3600.0
    owner: str = "behaviors"
    build_timeout_s: float = 1800.0
    pull_timeout_s: float = 600.0
    copy_timeout_s: float = 1800.0
    driver_timeout_s: float | None = DEFAULT_DRIVER_TIMEOUT_S
    _touched: dict[str, float] = field(default_factory=dict[str, float], repr=False, compare=False)

    # --- prepare ------------------------------------------------------------------------------

    async def prepare(self, spec: EnvironmentSpec) -> PreparedEnvironment:
        admitted = admit(spec, self.policy)  # a spec the policy refuses obtains nothing
        key = snapshot_key(
            PROVIDER, spec, admitted, no_new_privileges=self.policy.no_new_privileges
        )
        artifact_id = await self.store.build_of(key)
        if artifact_id is not None:
            record = await self.store.record(artifact_id)
            if record is not None and record.build_key == key:
                try:
                    await self._hold(artifact_id)
                except PinError as exc:
                    logger.info("can't reuse artifact %s (%s); building again", artifact_id, exc)
                else:
                    return from_manifest(spec, record.manifest)
        return await self._build(spec, key)

    async def _hold(self, artifact_id: str) -> None:
        """Pin the artifact for `hold_s`, then record a use."""
        await self.store.pin(
            [artifact_id],
            purpose="prepare",
            owner=self.owner,
            expires_at=self.store.now() + timedelta(seconds=self.hold_s),
        )
        await self.store.touch(artifact_id)
        self._touched[artifact_id] = time.monotonic()

    async def _build(self, spec: EnvironmentSpec, key: str) -> PreparedEnvironment:
        artifact_id = uuid.uuid4().hex
        layout = f"{MOUNT}/{artifact_dir(artifact_id)}"
        async with self._vm("image-store-build", read_only=False) as vm:
            async with vm.docker_connection() as connection:
                built = await self._docker(connection).prepare(spec)
            references = dict(built.images)
            if built.sidecar_image is not None:
                references[STORED_SIDECAR] = built.sidecar_image
            ids = await self._image_ids(vm, references)
            _check(await vm.exec(["mkdir", "-p", layout]), "creating the artifact's directory")
            for name, image_id in ids.items():
                _check(
                    await vm.exec(
                        [
                            "skopeo",
                            "copy",
                            "--quiet",
                            "--format",
                            "v2s2",
                            f"docker-daemon:{image_id}",
                            f"oci:{layout}:{name}",
                        ],
                        timeout_s=self.copy_timeout_s,
                    ),
                    f"copying {name}'s image into the store",
                )
            stored_images = await self._finish_layout(vm, artifact_id, layout, ids)
        prepared = await self._publish(artifact_id, key, built, stored_images)
        await self.store.remember_build(key, artifact_id)
        return prepared

    async def copy_in(
        self, prepared: PreparedEnvironment, credentials: Mapping[str, RegistryAuth]
    ) -> PreparedEnvironment:
        """Copy an environment prepared into a registry (EC2's ECR, say) into this store, as an
        artifact of its own, and return it prepared for this store: the same spec, grants and
        settings, each service run by its config digest. `credentials` reads each stored image's
        repository, keyed by its `StoredImage.store`; they reach the copy VM on stdin, into a
        file removed after the copy.

        Each image is copied by its manifest digest with `skopeo copy --format v2s2` (an index
        resolved to the manifest for `prepared.platform`): a Docker v2s2 image is written with
        its manifest and config as they are, so the copy has the source's image ID, and every
        image's config digest in the store is checked against the one recorded at the source.
        The copy is pinned for `hold_s` like a prepared build, and isn't offered to `prepare`:
        a spec built here is built here."""
        if not prepared.stored:
            raise ContainerError("only an environment whose images are stored can be copied in")
        sources = dict(prepared.stored_by_name())  # the sidecar's copy too
        missing = sorted({s.store for s in sources.values()} - set(credentials))
        if missing:
            raise ContainerError(f"no credentials to read {', '.join(missing)}")
        os_name, _, architecture = prepared.platform.partition("/")
        artifact_id = uuid.uuid4().hex
        layout = f"{MOUNT}/{artifact_dir(artifact_id)}"
        auth_file = "/run/behaviors-copy-auth.json"
        async with self._vm("image-store-copy", read_only=False) as vm:
            _check(await vm.exec(["mkdir", "-p", layout]), "creating the artifact's directory")
            for name, source in sorted(sources.items()):
                auth = credentials[source.store]
                token = base64.b64encode(f"{auth.username}:{auth.password}".encode()).decode()
                _check(
                    await vm.exec(
                        ["sh", "-c", f"umask 077 && cat > {auth_file}"],
                        input=json.dumps({"auths": {auth.registry: {"auth": token}}}).encode(),
                    ),
                    "handing the copy its credentials",
                )
                try:
                    _check(
                        await vm.exec(
                            [
                                "skopeo",
                                "copy",
                                "--quiet",
                                "--format",
                                "v2s2",
                                "--authfile",
                                auth_file,
                                "--override-os",
                                os_name,
                                "--override-arch",
                                architecture.partition("/")[0],
                                f"docker://{source.store}@{source.manifest_digest}",
                                f"oci:{layout}:{name}",
                            ],
                            timeout_s=self.copy_timeout_s,
                        ),
                        f"copying {name}'s image into the store",
                    )
                finally:
                    await vm.exec(["rm", "-f", auth_file])
            ids = {name: source.config_digest for name, source in sources.items()}
            stored_images = await self._finish_layout(vm, artifact_id, layout, ids)
        key = snapshot_key(
            PROVIDER,
            prepared.spec,
            prepared.admitted,
            no_new_privileges=prepared.no_new_privileges,
        )
        return await self._publish(artifact_id, key, prepared, stored_images)

    async def _finish_layout(
        self, vm: ModalVm, artifact_id: str, layout: str, ids: Mapping[str, str]
    ) -> dict[str, tuple[str, str]]:
        """Complete an artifact's layout on the VM (Docker's `manifest.json`, synced), wait until
        it reads back through the Volume's API as written, and check each image's config digest
        is the image ID it should have (`ids`). Returns each image's (manifest, config) digests
        as the Volume holds them."""
        written = json.loads(
            _check(
                await vm.exec(["python3", "-I", "-c", _LAYOUT_SCRIPT, layout]),
                "writing the artifact's manifest.json",
            )
        )
        _check(await vm.exec(["sync"], timeout_s=300.0), "syncing the store")
        await self.store.wait_visible(artifact_id, cast(dict[str, int], written["sizes"]))
        stored_images = await self.store.layout_images(artifact_id)
        written_images = {
            name: (str(pair[0]), str(pair[1]))
            for name, pair in cast(dict[str, list[str]], written["images"]).items()
        }
        if stored_images != written_images or set(stored_images) != set(ids):
            raise ContainerError(
                f"artifact {artifact_id} doesn't read back as written: {stored_images} through "
                f"the Volume, {written_images} on the VM"
            )
        changed = [
            f"{name} ({ids[name]} expected, {config} stored)"
            for name, (_, config) in sorted(stored_images.items())
            if config != ids[name]
        ]
        if changed:
            raise ContainerError(f"the store changed the images of {', '.join(changed)}")
        return stored_images

    async def _publish(
        self,
        artifact_id: str,
        key: str,
        source: PreparedEnvironment,
        stored_images: Mapping[str, tuple[str, str]],
    ) -> PreparedEnvironment:
        """Publish the artifact's record and hold it: `source` as prepared from this store."""
        stored = {
            name: StoredImage(self.store.location, artifact_id, manifest, config)
            for name, (manifest, config) in stored_images.items()
        }
        sidecar = stored.pop(STORED_SIDECAR, None)
        prepared = PreparedEnvironment(
            spec=source.spec,
            admitted=source.admitted,
            platform=source.platform,
            images={name: copy.config_digest for name, copy in stored.items()},
            no_new_privileges=source.no_new_privileges,
            sidecar_image=sidecar.config_digest if sidecar is not None else None,
            recipes=source.recipes,
            stored=stored,
            stored_sidecar=sidecar,
        )
        await self.store.publish(
            ArtifactRecord(
                artifact_id=artifact_id,
                build_key=key,
                published_at=self.store.now(),
                images=stored_images,
                manifest=to_manifest(prepared),
            )
        )
        await self._hold(artifact_id)
        return prepared

    def _docker(self, connection: DockerConnection) -> DockerProvider:
        return DockerProvider(
            policy=self.policy,
            build_timeout_s=self.build_timeout_s,
            pull_timeout_s=self.pull_timeout_s,
            connection=connection,
        )

    @staticmethod
    async def _image_ids(vm: ModalVm, images: Mapping[str, str]) -> dict[str, str]:
        """Each image's ID on the VM's daemon, by the name it is stored under (a pulled image
        is recorded by its registry digest, which a loaded copy doesn't carry)."""
        names = sorted(images)
        output = _check(
            await vm.exec(
                ["docker", "image", "inspect", "--format", "{{.Id}}", *(images[n] for n in names)]
            ),
            "reading the built images' IDs",
        )
        ids = output.split()
        if len(ids) != len(names):
            raise ContainerError(f"expected {len(names)} image IDs, got {output!r}")
        return dict(zip(names, ids, strict=True))

    @contextlib.asynccontextmanager
    async def _vm(self, role: str, *, read_only: bool) -> AsyncIterator[ModalVm]:
        """A build VM (open network, the Volume read-write) or a load VM (no network, the
        Volume read-only)."""
        volume = self.store.volume()
        network: dict[str, Any] = (
            {"block_network": True} if read_only else {"outbound_cidr_allowlist": [_EVERYWHERE]}
        )
        cpus, memory_mb = (
            (self.load_cpus, self.load_memory_mb)
            if read_only
            else (self.build_cpus, self.build_memory_mb)
        )
        async with self.vms.boot(
            image=None,
            cpu=(cpus, cpus),
            memory_mb=(memory_mb, memory_mb),
            timeout_s=int(self.build_lifetime_s),
            tags={TAG_ROLE: role, TAG_OWNER: self.owner},
            volumes={MOUNT: volume.read_only() if read_only else volume},
            driver_timeout_s=self.driver_timeout_s,
            **network,
        ) as vm:
            yield vm

    # --- boot_image ---------------------------------------------------------------------------

    def _stored(self, prepared: PreparedEnvironment) -> Mapping[str, StoredImage]:
        """Every stored copy the environment runs, the sidecar's included, all in this store."""
        stored = prepared.stored_by_name()
        if not stored:
            raise ContainerError(
                "this prepared environment's images aren't in a store; prepare it with this "
                "provider"
            )
        foreign = sorted({s.store for s in stored.values() if s.store != self.store.location})
        if foreign:
            raise ContainerError(
                f"this prepared environment's images are in {', '.join(foreign)}, not "
                f"{self.store.location}"
            )
        return stored

    async def boot_image(self, prepared: PreparedEnvironment) -> HostImage | None:
        stored = self._stored(prepared)
        artifacts = sorted({s.artifact_id for s in stored.values()})
        for artifact_id in artifacts:
            await self._use(artifact_id)
        key = snapshot_cache_key((s.manifest_digest, s.config_digest) for s in stored.values())
        cached = await self.store.cached_snapshot(key)
        if cached is not None:
            expires_at = cached.image.expires_at
            if expires_at is None or expires_at - _EXPIRY_MARGIN > datetime.now(UTC):
                return cached.image
        for artifact_id in artifacts:
            record = await self.store.record(artifact_id)
            if record is None:
                raise ContainerError(
                    f"artifact {artifact_id} is no longer in {self.store.location} (it was "
                    "reclaimed); prepare the environment again"
                )
            missing = [
                name
                for name, s in stored.items()
                if s.artifact_id == artifact_id
                and record.images.get(name) != (s.manifest_digest, s.config_digest)
            ]
            if missing:
                raise ContainerError(
                    f"artifact {artifact_id} doesn't hold the images recorded for "
                    f"{', '.join(sorted(missing))}"
                )
        ttl_s = int(self.store.idle.total_seconds())
        async with self._vm("image-store-load", read_only=True) as vm:
            for artifact_id in artifacts:
                directory = f"{MOUNT}/{artifact_dir(artifact_id)}"
                _check(
                    await vm.exec(
                        [
                            "bash",
                            "-o",
                            "pipefail",
                            "-c",
                            f'tar -C "$0" -cf - {" ".join(LAYOUT_FILES)} | docker load',
                            directory,
                        ],
                        timeout_s=self.copy_timeout_s,
                    ),
                    f"loading artifact {artifact_id}",
                )
            await self._check_ids(vm, stored)
            image_id = await vm.snapshot(ttl_s=ttl_s)
        image = HostImage(PROVIDER, image_id, datetime.now(UTC) + timedelta(seconds=ttl_s))
        digests = sorted({(s.manifest_digest, s.config_digest) for s in stored.values()})
        await self.store.cache_snapshot(key, SnapshotRecord(image, {"digests": digests}))
        return image

    @staticmethod
    async def _check_ids(vm: ModalVm, stored: Mapping[str, StoredImage]) -> None:
        """Every loaded image's ID must be its recorded config digest."""
        names = sorted(stored)
        result = await vm.exec(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                *(stored[n].config_digest for n in names),
            ]
        )
        ids = result.stdout.split() if result.exit_code == 0 else []
        expected = [stored[n].config_digest for n in names]
        if ids != expected:
            raise ContainerError(
                "the loaded images' IDs aren't their recorded config digests: expected "
                f"{dict(zip(names, expected, strict=True))}, the daemon reports "
                f"{(result.stdout or result.stderr).strip()[-2000:]}"
            )

    async def _use(self, artifact_id: str) -> None:
        """Record a use, at most every `_TOUCH_EVERY_S` per artifact from this process."""
        last = self._touched.get(artifact_id)
        if last is not None and time.monotonic() - last < _TOUCH_EVERY_S:
            return
        await self.store.touch(artifact_id)
        self._touched[artifact_id] = time.monotonic()

    async def load(self, connection: DockerConnection, prepared: PreparedEnvironment) -> None:
        """Nothing: the host booted with the images in its store."""
