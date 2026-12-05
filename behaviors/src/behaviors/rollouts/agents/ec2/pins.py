"""Pins on EC2: the installation's `Retention` (`hosts/retention.py` has the states and rules).

A pin covers one immutable `PreparedEnvironment` (a sweep keeps the ids of the pins for the
environments it prepared), or a set of artifact IDs. A pin's record lists the artifacts it keeps;
for an environment, alongside it are the spec's files (`spec.tar`) and the exact prepared
manifest (`manifest.json`), so loading a pin gives back precisely what was pinned, never a
re-preparation.

A pin is created `pending` with a short deadline, then acquires each artifact (adding its id to
the artifact record's `references`, refused unless the artifact is `published` and holds, in its
repository, every image the environment runs from it, by digest), then completes
(`pending -> active`), only while its deadline (less a clock-skew margin) hasn't passed; the
janitor abandons a pending pin only after the deadline plus that margin, so a driver paused past
it fails rather than reporting success later. An active pin ends when released, or at its fixed
`expires_at`. Reclamation keeps an artifact while any pending or unexpired active pin references
it.

Every write is conditional and settles before a cancellation takes effect; transforms are
idempotent, so a write whose reply was lost is recognised when read back. A pin its caller never
received (a failure or cancellation partway) is abandoned or released on the way out.

The pin's owner is a label for people: any driver of the installation may read or change any pin.
"""

import io
import json
import tarfile
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio

from behaviors.rollouts.agents.containers.prepared import (
    PreparedEnvironment,
    from_manifest,
    to_manifest,
)
from behaviors.rollouts.agents.containers.spec import EnvironmentSpec
from behaviors.rollouts.agents.ec2 import names
from behaviors.rollouts.agents.ec2.artifacts import (
    PUBLISHED,
    Records,
    artifact_key,
    parse_time,
)
from behaviors.rollouts.agents.hosts.retention import (
    PENDING_FOR,
    Pin,
    PinError,
    PinState,
    artifacts_of,
)

SKEW = timedelta(minutes=names.PIN_SKEW_MINUTES)


def pin_prefix(pin_id: str) -> str:
    return f"{names.PIN_RECORDS_PREFIX}{pin_id}/"


def pin_key(pin_id: str) -> str:
    return pin_prefix(pin_id) + "record.json"


def pin_from_record(data: Mapping[str, Any]) -> Pin:
    """A pin record as the shared `Pin`. A record whose times are missing (none written here
    are) reads as abandoned, so it never keeps anything."""
    created_at = parse_time(data.get("created_at"))
    pending_until = parse_time(data.get("pending_until"))
    try:
        state = PinState(str(data.get("state", "")))
    except ValueError:
        state = PinState.ABANDONED
    if created_at is None or pending_until is None:
        state = PinState.ABANDONED
    epoch = datetime.min.replace(tzinfo=UTC)
    return Pin(
        pin_id=str(data.get("pin_id", "")),
        artifacts=tuple(str(a) for a in data.get("artifacts", [])),
        purpose=str(data.get("purpose", "")),
        owner=str(data.get("owner", "")),
        created_at=created_at or epoch,
        pending_until=pending_until or epoch,
        expires_at=parse_time(data.get("expires_at")),
        state=state,
    )


@dataclass
class Pins:
    """The installation's pins: its `Retention` (see the module docstring)."""

    records: Records
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))

    async def pin(
        self,
        target: PreparedEnvironment | Collection[str],
        *,
        purpose: str,
        owner: str = "behaviors",
        expires_at: datetime | None = None,
    ) -> Pin:
        """Pin a prepared environment's artifacts, or the given artifact IDs, until `expires_at`
        (None: until released). Raises `PinError` if an artifact can't be acquired (it is not
        published, or doesn't hold what the environment runs) or the pin's deadline passed;
        nothing is left pinned then."""
        artifacts = list(artifacts_of(target))
        prepared = target if isinstance(target, PreparedEnvironment) else None
        # What each artifact must hold for this pin to protect what the environment runs.
        needs: dict[str, set[tuple[str, str]]] = {artifact_id: set() for artifact_id in artifacts}
        if prepared is not None:
            for stored in prepared.stored_by_name().values():
                repository = stored.store.partition("/")[2]
                needs[stored.artifact_id].add((repository, stored.manifest_digest))
        pin_id = uuid.uuid4().hex
        now = self.now()
        record = {
            "pin_id": pin_id,
            "state": names.PIN_PENDING,
            "purpose": purpose,
            "owner": owner,
            "artifacts": artifacts,
            "created_at": _iso(now),
            "pending_until": _iso(now + PENDING_FOR),
            "expires_at": _iso(expires_at) if expires_at is not None else None,
        }
        if not await self.records.create(pin_key(pin_id), record):
            raise PinError(f"pin {pin_id} already exists")
        try:
            prefix = pin_prefix(pin_id)
            if prepared is not None:
                await self.records.put_bytes(prefix + "spec.tar", spec_archive(prepared.spec))
                await self.records.put_bytes(
                    prefix + "manifest.json",
                    json.dumps(to_manifest(prepared), sort_keys=True).encode(),
                )
            for artifact_id in artifacts:
                if await self._acquire(artifact_id, needs[artifact_id], pin_id) is None:
                    raise PinError(
                        f"artifact {artifact_id} can't be pinned for this environment: "
                        + await self._why_not(artifact_id, needs[artifact_id])
                    )
            completed = await self.records.update(pin_key(pin_id), self._complete)
            if completed is None or completed.get("state") != names.PIN_ACTIVE:
                raise PinError(f"pin {pin_id} missed its deadline and was abandoned")
        except BaseException:
            with anyio.CancelScope(shield=True):
                await self._unwind(pin_id)
            raise
        return pin_from_record(completed)

    async def release(self, pin_id: str) -> bool:
        """Release an active pin; True once it is released (also if it already was). False for a
        pin that is pending, abandoned, or doesn't exist."""

        def release(data: Mapping[str, Any]) -> Mapping[str, Any] | None:
            if data.get("state") == names.PIN_RELEASED:
                return data
            if data.get("state") != names.PIN_ACTIVE:
                return None
            return {**data, "state": names.PIN_RELEASED, "ended_at": _iso(self.now())}

        return await self.records.update(pin_key(pin_id), release) is not None

    async def get(self, pin_id: str) -> Pin | None:
        found = await self.records.read(pin_key(pin_id))
        return pin_from_record(found.data) if found is not None else None

    async def list(self) -> list[Pin]:
        pins: list[Pin] = []
        for key in await self.records.keys(names.PIN_RECORDS_PREFIX):
            if key.endswith("/record.json"):
                found = await self.records.read(key)
                if found is not None:
                    pins.append(pin_from_record(found.data))
        return sorted(pins, key=lambda p: p.created_at)

    async def load(self, pin_id: str) -> PreparedEnvironment:
        """The exact prepared environment an active pin of one holds."""
        pin = await self.get(pin_id)
        if pin is None or pin.state is not PinState.ACTIVE:
            raise PinError(
                f"pin {pin_id} is {pin.state.value if pin is not None else 'missing'}; only an "
                "active pin's environment can be used"
            )
        prefix = pin_prefix(pin_id)
        archive = await self.records.get_bytes(prefix + "spec.tar")
        manifest = await self.records.get_bytes(prefix + "manifest.json")
        if archive is None or manifest is None:
            raise PinError(f"pin {pin_id} keeps artifacts, not an environment")
        return from_manifest(read_spec_archive(archive), json.loads(manifest))

    # --- internals ----------------------------------------------------------------------------

    async def _acquire(
        self, artifact_id: str, holds: set[tuple[str, str]], pin_id: str
    ) -> dict[str, Any] | None:
        now = _iso(self.now())

        def acquire(data: Mapping[str, Any]) -> Mapping[str, Any] | None:
            if data.get("state") != PUBLISHED or _missing(data, holds):
                return None
            references = list(data.get("references", []))
            if pin_id in references:
                return data
            last = str(data.get("last_acquired_at") or "")
            return {
                **data,
                "references": [*references, pin_id],
                "last_acquired_at": max(last, now),
            }

        return await self.records.update(artifact_key(artifact_id), acquire)

    async def _why_not(self, artifact_id: str, holds: set[tuple[str, str]]) -> str:
        found = await self.records.read(artifact_key(artifact_id))
        if found is None:
            return "it doesn't exist"
        if found.data.get("state") != PUBLISHED:
            return f"it is {found.data.get('state')}, not published; prepare the environment again"
        missing = sorted(
            f"{repository}@{digest}" for repository, digest in _missing(found.data, holds)
        )
        return f"it doesn't hold {', '.join(missing)}"

    def _complete(self, data: Mapping[str, Any]) -> Mapping[str, Any] | None:
        if data.get("state") == names.PIN_ACTIVE:
            return data
        if data.get("state") != names.PIN_PENDING:
            return None
        deadline = parse_time(data.get("pending_until"))
        if deadline is None or self.now() >= deadline - SKEW:
            return None  # too late: the janitor may abandon it from `pending_until` + SKEW
        return {**data, "state": names.PIN_ACTIVE, "activated_at": _iso(self.now())}

    async def _unwind(self, pin_id: str) -> None:
        """Leave a pin the caller never received in a terminal state: abandoned if pending,
        released if it became active anyway (the completion landed but its reply didn't)."""

        def unwind(data: Mapping[str, Any]) -> Mapping[str, Any] | None:
            state = data.get("state")
            if state == names.PIN_PENDING:
                return {**data, "state": names.PIN_ABANDONED, "ended_at": _iso(self.now())}
            if state == names.PIN_ACTIVE:
                return {**data, "state": names.PIN_RELEASED, "ended_at": _iso(self.now())}
            return data

        try:
            await self.records.update(pin_key(pin_id), unwind)
        except Exception:
            pass  # the janitor abandons a pending pin after its deadline


def _missing(data: Mapping[str, Any], holds: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """The (repository, digest) pairs an artifact record doesn't hold."""
    images = data.get("images", {})
    digests = {
        str(image.get("digest"))
        for image in (images.values() if isinstance(images, Mapping) else [])
        if isinstance(image, Mapping)
    }
    repository = data.get("repository")
    return {(r, d) for r, d in holds if r != repository or d not in digests}


def spec_archive(spec: EnvironmentSpec) -> bytes:
    """The spec's files as a deterministic tar archive."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for path in sorted(spec.files):
            data = spec.files[path]
            info = tarfile.TarInfo(path)
            info.size = len(data)
            info.mtime = 0
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def read_spec_archive(archive: bytes) -> EnvironmentSpec:
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            extracted = tar.extractfile(member)
            if extracted is not None:
                files[member.name] = extracted.read()
    return EnvironmentSpec(files)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")
