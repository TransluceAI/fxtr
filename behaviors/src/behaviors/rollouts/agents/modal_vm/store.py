"""A Modal installation's image store: one Volume of OCI image layouts with their records and
pins, and a Dict that settles reclamation and caches lookups.

The Volume (`volume_name`) holds:

```
artifacts/<artifact-id>/
    oci-layout, index.json, blobs/sha256/...   one OCI image layout with every service image of
                                               one build, each named by its service
                                               (`org.opencontainers.image.ref.name`)
    manifest.json                              Docker's list of the same images, so that a
                                               classic-store daemon can `docker load` the layout
    record.json                                written once, after everything above: the artifact
                                               is published (ArtifactRecord)
    last_used                                  its last use, as an ISO time; overwritten
pins/<pin-id>.json                             a pin, written once, pending
pins/<pin-id>.active                           written once each: the pin completed, was
pins/<pin-id>.released                         released, or was abandoned. Released and
pins/<pin-id>.abandoned                        abandoned take precedence over active.
```

Every name an artifact or pin writes is random and its own, so no two writers create the same
file: a Volume's create-if-absent is not exclusive (racing writers all succeed, and the last
content wins), so nothing relies on it. Layers are shared only within an artifact, so deleting
an artifact is removing its directory.

The Dict (`dict_name`) holds what needs a single winner or may be lost:

- `reclaim/<artifact-id>`: the janitor's claim on an artifact it is about to delete, created
  with `skip_if_exists`, which is exclusive.
- `build/<key>`: which artifact holds the build of a spec (`hosts.images.snapshot_key`).
- `snapshot/<key>`: a VM snapshot whose Docker holds a set of stored images, loaded and checked
  (`snapshot_cache_key`).

A Dict entry expires after 7 days without reads or writes, so it never holds a record: losing a
`build/` or `snapshot/` entry costs a rebuild or a reload, never a wrong result.

**Pinning and reclaiming can't both proceed.** A driver pinning an artifact writes its pin
first, then checks that the artifact's record is still there and that no claim exists for it. The
janitor creates its claim first, waits a grace period, then reads the pins again, and deletes
only if no live pin references the artifact. Each writes before it reads what the other writes,
and a write to the Volume or the Dict is visible to the next reader at once, so at least one of
them sees the other. The janitor reads the Volume through the API, never a mount, whose view can
be stale.

Every call into Modal's client runs in a worker thread, on its blocking interface.
"""

import hashlib
import io
import json
import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import anyio

from behaviors.rollouts.agents.containers.prepared import PreparedEnvironment
from behaviors.rollouts.agents.hosts.images import SnapshotRecord
from behaviors.rollouts.agents.hosts.retention import (
    CLOCK_SKEW,
    DEFAULT_IDLE,
    PENDING_FOR,
    Pin,
    PinError,
    PinState,
    artifacts_of,
    utc_now,
)
from behaviors.rollouts.agents.modal_vm.vms import call, call_settled

if TYPE_CHECKING:
    import modal

ARTIFACTS = "artifacts"
PINS = "pins"
RECORD = "record.json"
LAST_USED = "last_used"
# The files of an artifact's layout that `docker load` reads, as a tar stream of the directory.
LAYOUT_FILES = ("oci-layout", "index.json", "manifest.json", "blobs")
_MARKERS = (PinState.ACTIVE, PinState.RELEASED, PinState.ABANDONED)
_REF_NAME = "org.opencontainers.image.ref.name"
# Bumped when what a snapshot of loaded images holds changes (the VM image, how images load).
_SNAPSHOT_CACHE_VERSION = "modal-store-snapshot-1"


def artifact_dir(artifact_id: str) -> str:
    return f"{ARTIFACTS}/{artifact_id}"


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _not_found(exc: BaseException) -> bool:
    """Whether a Volume call failed because the path doesn't exist. Removing a missing file
    raises Modal's `InvalidError` with "No such file or directory"."""
    return (
        isinstance(exc, FileNotFoundError)
        or type(exc).__name__ == "NotFoundError"
        or "No such file or directory" in str(exc)
    )


def snapshot_cache_key(digests: Iterable[tuple[str, str]]) -> str:
    """The snapshot cache's key for a set of stored images, as (manifest digest, config digest)
    pairs: a snapshot holds exactly the images loaded from them, whatever spec they came from."""
    identity = json.dumps([_SNAPSHOT_CACHE_VERSION, sorted(set(digests))])
    return hashlib.sha256(identity.encode()).hexdigest()


@dataclass(frozen=True)
class ArtifactRecord:
    """An artifact's `record.json`: what it holds, written once when it is complete.

    Attributes:
        artifact_id: The artifact.
        build_key: The build it holds (`hosts.images.snapshot_key` of its spec and grants).
        published_at: When it was published.
        images: Each service's (manifest digest, config digest) in its layout.
        manifest: The prepared environment it was built for (`prepared.to_manifest`), whose
            `stored` names this artifact.
    """

    artifact_id: str
    build_key: str
    published_at: datetime
    images: Mapping[str, tuple[str, str]]
    manifest: Mapping[str, object]

    def to_json(self) -> str:
        return json.dumps(
            {
                "artifact_id": self.artifact_id,
                "state": "published",
                "build_key": self.build_key,
                "published_at": _iso(self.published_at),
                "images": {
                    name: {"manifest_digest": manifest, "config_digest": config}
                    for name, (manifest, config) in self.images.items()
                },
                "manifest": dict(self.manifest),
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, text: str | bytes) -> "ArtifactRecord":
        data = cast(dict[str, Any], json.loads(text))
        published_at = _time(data.get("published_at"))
        if data.get("state") != "published" or published_at is None:
            raise ValueError("not a published artifact record")
        images = cast(dict[str, dict[str, str]], data["images"])
        return cls(
            artifact_id=str(data["artifact_id"]),
            build_key=str(data["build_key"]),
            published_at=published_at,
            images={
                name: (str(image["manifest_digest"]), str(image["config_digest"]))
                for name, image in images.items()
            },
            manifest=cast(Mapping[str, object], data["manifest"]),
        )


@dataclass(frozen=True)
class PinFiles:
    """A pin as its files on the Volume show it.

    Attributes:
        pin: The pin, its state read from its markers.
        markers: When each marker was written (the Volume's modification time).
    """

    pin: Pin
    markers: Mapping[PinState, datetime]

    @property
    def ended_at(self) -> datetime | None:
        """When the pin stopped keeping its artifacts, if it has: its release or abandonment,
        or the expiry of an active pin."""
        for state in (PinState.ABANDONED, PinState.RELEASED):
            if state in self.markers:
                return self.markers[state]
        if self.pin.state is PinState.ACTIVE:
            return self.pin.expires_at
        return None


def _pin_json(pin: Pin) -> str:
    return json.dumps(
        {
            "pin_id": pin.pin_id,
            "artifacts": list(pin.artifacts),
            "purpose": pin.purpose,
            "owner": pin.owner,
            "created_at": _iso(pin.created_at),
            "pending_until": _iso(pin.pending_until),
            "expires_at": _iso(pin.expires_at) if pin.expires_at is not None else None,
        },
        sort_keys=True,
    )


def _pin_from_json(text: str | bytes, markers: Collection[PinState]) -> Pin:
    data = cast(dict[str, Any], json.loads(text))
    created_at, pending_until = _time(data.get("created_at")), _time(data.get("pending_until"))
    if created_at is None or pending_until is None:
        raise ValueError("a pin record needs created_at and pending_until")
    if PinState.ABANDONED in markers:
        state = PinState.ABANDONED
    elif PinState.RELEASED in markers:
        state = PinState.RELEASED
    elif PinState.ACTIVE in markers:
        state = PinState.ACTIVE
    else:
        state = PinState.PENDING
    return Pin(
        pin_id=str(data["pin_id"]),
        artifacts=tuple(str(a) for a in data.get("artifacts", [])),
        purpose=str(data.get("purpose", "")),
        owner=str(data.get("owner", "")),
        created_at=created_at,
        pending_until=pending_until,
        expires_at=_time(data.get("expires_at")),
        state=state,
    )


@dataclass(frozen=True)
class ModalStore:
    """One installation's image store on Modal (see the module docstring). It implements
    `hosts.retention.Retention` for the installation's pins.

    Attributes:
        volume_name: The Volume holding artifacts, records and pins, created if missing.
        dict_name: The Dict holding claims and caches, created if missing.
        environment_name: The Modal environment, or None for the configured default.
        idle: How long an unpinned artifact is kept after its last use; also the longest a
            snapshot of loaded images is kept.
        pending_for: How long a pin may stay pending.
        skew: The clock-skew margin on every deadline.
        clock: The current time (a parameter for tests).
    """

    volume_name: str = "behaviors-images"
    dict_name: str = "behaviors-images"
    environment_name: str | None = None
    idle: timedelta = DEFAULT_IDLE
    pending_for: timedelta = PENDING_FOR
    skew: timedelta = CLOCK_SKEW
    clock: Any = field(default=utc_now, repr=False, compare=False)

    @property
    def location(self) -> str:
        """The store, as a `StoredImage` names it."""
        return f"modal-volume:{self.volume_name}"

    def now(self) -> datetime:
        return cast(datetime, self.clock())

    # --- Modal objects ------------------------------------------------------------------------

    def volume(self) -> "modal.Volume":
        """The Volume, looked up lazily (no call is made until it is used)."""
        import modal

        return modal.Volume.from_name(
            self.volume_name, create_if_missing=True, environment_name=self.environment_name
        )

    def _dict(self) -> "modal.Dict":
        import modal

        return modal.Dict.from_name(
            self.dict_name, create_if_missing=True, environment_name=self.environment_name
        )

    # --- files, through the Volume's API ------------------------------------------------------

    async def read(self, path: str) -> bytes | None:
        """A file's contents, or None if it doesn't exist."""

        def read() -> bytes | None:
            try:
                return b"".join(self.volume().read_file(path))
            except Exception as exc:
                if _not_found(exc):
                    return None
                raise

        return await call(read)

    async def _write(self, path: str, data: bytes, *, overwrite: bool) -> None:
        def write() -> None:
            with self.volume().batch_upload(force=overwrite) as batch:
                batch.put_file(io.BytesIO(data), path)

        await call_settled(write)

    async def write_once(self, path: str, data: bytes) -> None:
        """Create a file. Raises `FileExistsError` if it is there already (only a sequential
        writer is refused: two racing creates may both succeed)."""
        await self._write(path, data, overwrite=False)

    async def overwrite(self, path: str, data: bytes) -> None:
        await self._write(path, data, overwrite=True)

    async def listdir(self, path: str, *, recursive: bool = False) -> list[Any]:
        """The entries under `path` (Modal's `FileEntry`s), or [] if it doesn't exist."""

        def listdir() -> list[Any]:
            try:
                return list(self.volume().listdir(path, recursive=recursive))
            except Exception as exc:
                if _not_found(exc):
                    return []
                raise

        return await call(listdir)

    async def remove(self, path: str) -> None:
        """Remove a file or a directory with everything in it; nothing if it is gone."""

        def remove() -> None:
            try:
                self.volume().remove_file(path, recursive=True)
            except Exception as exc:
                if not _not_found(exc):
                    raise

        await call_settled(remove)

    # --- the Dict -----------------------------------------------------------------------------

    async def dict_get(self, key: str) -> Any:
        return await call(lambda: self._dict().get(key))

    async def dict_put(self, key: str, value: Any, *, skip_if_exists: bool = False) -> bool:
        """Set `key`; with `skip_if_exists`, only if it is absent, and True if this call created
        it (exactly one of racing callers gets True)."""
        result = await call_settled(
            lambda: self._dict().put(key, value, skip_if_exists=skip_if_exists)
        )
        return result is not False

    async def dict_pop(self, key: str) -> None:
        await call_settled(lambda: self._dict().pop(key, None))

    # --- artifacts ----------------------------------------------------------------------------

    async def record(self, artifact_id: str) -> ArtifactRecord | None:
        """The artifact's record, or None if it isn't published (or was reclaimed)."""
        text = await self.read(f"{artifact_dir(artifact_id)}/{RECORD}")
        return ArtifactRecord.from_json(text) if text is not None else None

    async def publish(self, record: ArtifactRecord) -> None:
        """Write the record of an artifact whose layout is complete, and its first use."""
        directory = artifact_dir(record.artifact_id)
        await self.write_once(f"{directory}/{RECORD}", record.to_json().encode())
        await self.overwrite(f"{directory}/{LAST_USED}", _iso(record.published_at).encode())

    async def touch(self, artifact_id: str) -> None:
        """Record a use of the artifact now."""
        await self.overwrite(f"{artifact_dir(artifact_id)}/{LAST_USED}", _iso(self.now()).encode())

    async def last_used(self, artifact_id: str) -> datetime | None:
        text = await self.read(f"{artifact_dir(artifact_id)}/{LAST_USED}")
        return _time(text.decode(errors="replace").strip()) if text is not None else None

    async def artifact_ids(self) -> list[str]:
        entries = await self.listdir(ARTIFACTS)
        return sorted({entry.path.rstrip("/").rsplit("/", 1)[-1] for entry in entries})

    async def layout_images(self, artifact_id: str) -> dict[str, tuple[str, str]]:
        """Each image in the artifact's layout, by its name there, as (manifest digest, config
        digest), read from the Volume's API."""
        directory = artifact_dir(artifact_id)
        index = await self.read(f"{directory}/index.json")
        if index is None:
            raise FileNotFoundError(f"{directory}/index.json")
        images: dict[str, tuple[str, str]] = {}
        for descriptor in cast(list[dict[str, Any]], json.loads(index)["manifests"]):
            name = str(cast(dict[str, Any], descriptor.get("annotations", {})).get(_REF_NAME, ""))
            digest = str(descriptor["digest"])
            manifest = await self.read(f"{directory}/blobs/{digest.replace(':', '/')}")
            if manifest is None:
                raise FileNotFoundError(f"{directory}: the manifest {digest}")
            config = str(cast(dict[str, Any], json.loads(manifest))["config"]["digest"])
            images[name] = (digest, config)
        return images

    async def wait_visible(
        self, artifact_id: str, sizes: Mapping[str, int], *, timeout_s: float = 300.0
    ) -> None:
        """Wait until every file of an artifact written through a mount (path under the
        artifact's directory, and size) can be read through the API: a mount's writes become
        visible to other clients some seconds after they are synced."""
        directory = artifact_dir(artifact_id)
        with anyio.fail_after(timeout_s):
            while True:
                entries = await self.listdir(directory, recursive=True)
                seen = {
                    entry.path.removeprefix(directory + "/"): int(entry.size) for entry in entries
                }
                if all(seen.get(path) == size for path, size in sizes.items()):
                    return
                await anyio.sleep(2.0)

    # --- caches ---------------------------------------------------------------------------------

    async def build_of(self, key: str) -> str | None:
        """The artifact last recorded as holding the build `key`, if any (a hint)."""
        value = await self.dict_get(f"build/{key}")
        return value if isinstance(value, str) else None

    async def remember_build(self, key: str, artifact_id: str) -> None:
        await self.dict_put(f"build/{key}", artifact_id)

    async def cached_snapshot(self, key: str) -> SnapshotRecord | None:
        value = await self.dict_get(f"snapshot/{key}")
        return SnapshotRecord.from_json(value) if isinstance(value, str) else None

    async def cache_snapshot(self, key: str, record: SnapshotRecord) -> None:
        await self.dict_put(f"snapshot/{key}", record.to_json())

    async def forget_snapshot(self, key: str) -> str | None:
        """Drop a cached snapshot and delete it from Modal; returns its image ID if there was
        one. Deleting a snapshot that is gone already succeeds."""
        record = await self.cached_snapshot(key)
        if record is None:
            return None
        await self.dict_pop(f"snapshot/{key}")
        await self.delete_snapshot(record.image.reference)
        return record.image.reference

    async def delete_snapshot(self, image_id: str) -> None:
        import modal.experimental

        def delete() -> None:
            try:
                # Blocking at run time; typed as a coroutine function.
                cast(Any, modal.experimental).image_delete(image_id)
            except Exception as exc:
                if not _not_found(exc):
                    raise

        await call_settled(delete)

    # --- claims -------------------------------------------------------------------------------

    async def claimed(self, artifact_id: str) -> bool:
        return await self.dict_get(f"reclaim/{artifact_id}") is not None

    async def claim(self, artifact_id: str) -> bool:
        """Claim an artifact for deletion; False if a claim was there already."""
        return await self.dict_put(f"reclaim/{artifact_id}", _iso(self.now()), skip_if_exists=True)

    async def unclaim(self, artifact_id: str) -> None:
        await self.dict_pop(f"reclaim/{artifact_id}")

    # --- pins (Retention) ---------------------------------------------------------------------

    async def pin(
        self,
        target: PreparedEnvironment | Collection[str],
        *,
        purpose: str,
        owner: str = "behaviors",
        expires_at: datetime | None = None,
    ) -> Pin:
        """Pin artifacts (see `Retention.pin`): write the pin, pending; check that each artifact
        is published and unclaimed; complete it before its deadline. A pin that fails any of
        these is abandoned."""
        artifacts = artifacts_of(target)
        now = self.now().replace(microsecond=0)  # as recorded
        if expires_at is not None:
            expires_at = expires_at.replace(microsecond=0)
        pin = Pin(
            pin_id=uuid.uuid4().hex,
            artifacts=artifacts,
            purpose=purpose,
            owner=owner,
            created_at=now,
            pending_until=now + self.pending_for,
            expires_at=expires_at,
            state=PinState.PENDING,
        )
        await self.write_once(f"{PINS}/{pin.pin_id}.json", _pin_json(pin).encode())
        try:
            for artifact_id in artifacts:
                if await self.read(f"{artifact_dir(artifact_id)}/{RECORD}") is None:
                    raise PinError(f"artifact {artifact_id} isn't in the store (or was reclaimed)")
                if await self.claimed(artifact_id):
                    raise PinError(f"artifact {artifact_id} is being reclaimed")
            if self.now() >= pin.pending_until - self.skew:
                raise PinError(f"pin {pin.pin_id} missed its deadline")
            await self._mark(pin.pin_id, PinState.ACTIVE)
        except BaseException:
            with anyio.CancelScope(shield=True):
                try:
                    await self._mark(pin.pin_id, PinState.ABANDONED)
                except Exception:  # the janitor abandons it after its deadline
                    pass
            raise
        return replace(pin, state=PinState.ACTIVE)

    async def release(self, pin_id: str) -> bool:
        pin = await self.get(pin_id)
        if pin is None:
            return False
        if pin.state is PinState.RELEASED:
            return True
        if pin.state is not PinState.ACTIVE:
            return False
        try:
            await self._mark(pin_id, PinState.RELEASED)
        except FileExistsError:
            pass
        return True

    async def get(self, pin_id: str) -> Pin | None:
        names = {entry.path.rstrip("/").rsplit("/", 1)[-1] for entry in await self.listdir(PINS)}
        markers = [state for state in _MARKERS if f"{pin_id}.{state.value}" in names]
        text = await self.read(f"{PINS}/{pin_id}.json")
        return _pin_from_json(text, markers) if text is not None else None

    async def abandon(self, pin_id: str) -> None:
        try:
            await self._mark(pin_id, PinState.ABANDONED)
        except FileExistsError:
            pass

    async def pin_files(self) -> dict[str, PinFiles]:
        """Every pin on the Volume, with when its markers were written, read through the API.
        A marker without its pin's record (a pin being deleted) is ignored."""
        records: dict[str, None] = {}
        markers: dict[str, dict[PinState, datetime]] = {}
        for entry in await self.listdir(PINS):
            name = entry.path.rstrip("/").rsplit("/", 1)[-1]
            pin_id, _, suffix = name.rpartition(".")
            if suffix == "json":
                records[pin_id] = None
            elif suffix in {state.value for state in _MARKERS}:
                markers.setdefault(pin_id, {})[PinState(suffix)] = datetime.fromtimestamp(
                    int(entry.mtime), UTC
                )
        pins: dict[str, PinFiles] = {}
        for pin_id in sorted(records):
            text = await self.read(f"{PINS}/{pin_id}.json")
            if text is None:
                continue
            found = markers.get(pin_id, {})
            pins[pin_id] = PinFiles(_pin_from_json(text, found.keys()), found)
        return pins

    async def pins(self) -> list[Pin]:
        return [files.pin for files in (await self.pin_files()).values()]

    async def delete_pin(self, pin: PinFiles) -> None:
        """Remove a pin's record, then its markers: a marker without its record is ignored,
        while a record without its markers would read as pending."""
        await self.remove(f"{PINS}/{pin.pin.pin_id}.json")
        for state in pin.markers:
            await self.remove(f"{PINS}/{pin.pin.pin_id}.{state.value}")

    async def _mark(self, pin_id: str, state: PinState) -> None:
        await self.write_once(f"{PINS}/{pin_id}.{state.value}", _iso(self.now()).encode())
