"""The janitor of a Modal store: one pass, `reclaim_once`, that a scheduled Modal Function runs
(`janitor_app.py`) and that can be run by hand.

A pass, reading the Volume only through its API:

1. Abandons pending pins past their deadline plus the clock-skew margin (a driver completes a
   pin only before its deadline less the margin), and deletes pins that ended more than
   `pin_grace` ago.
2. Deletes artifacts that never published a record, once nothing has been written to them for
   `unpublished_after` (longer than a build VM can live): a failed or abandoned build.
3. Reclaims every published artifact that is idle and unpinned (`hosts.retention.reclaimable`):
   it claims each in the Dict (`reclaim/<artifact-id>`, created with `skip_if_exists`), waits
   `grace_s`, and reads the pins and last uses again. An artifact a live pin now references, or
   that was used meanwhile, is kept and its claim removed. Otherwise its directory is deleted,
   then its cached snapshot (deleted from Modal) and build entry, then the claim. Why a driver
   pinning the artifact meanwhile can't lose is in `store.py`'s docstring.

Claims are made only by the janitor, which runs one container at a time, so a claim found
already there is one a pass left behind (it failed partway); the pass goes on with it. A failed
step leaves its claim, so drivers keep treating the artifact as gone until a later pass finishes.
"""

import logging
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

import anyio

from behaviors.rollouts.agents.hosts.retention import (
    ArtifactUse,
    Pin,
    PinState,
    pin_is_live,
    reclaimable,
)
from behaviors.rollouts.agents.modal_vm.store import (
    RECORD,
    ArtifactRecord,
    ModalStore,
    artifact_dir,
    snapshot_cache_key,
)

logger = logging.getLogger(__name__)

DEFAULT_GRACE_S = 60.0
DEFAULT_UNPUBLISHED_AFTER = timedelta(days=2)
DEFAULT_PIN_GRACE = timedelta(days=7)


@dataclass
class ReclaimReport:
    """What one pass did.

    Attributes:
        started_at: When the pass started.
        abandoned_pins: Pending pins past their deadline, now abandoned.
        deleted_pins: Pins that had ended more than the pin grace period ago, deleted.
        unpublished_deleted: Artifacts that never published, deleted.
        reclaimed: Artifacts deleted as idle and unpinned.
        kept: Artifacts claimed for deletion and then kept: a live pin or a use appeared.
        stale_claims: Claims a previous pass had left, taken over.
        deleted_snapshots: Cached snapshots of reclaimed artifacts, deleted from Modal.
        failures: What went wrong, one line each; the rest of the pass went on.
    """

    started_at: datetime
    abandoned_pins: list[str] = field(default_factory=list[str])
    deleted_pins: list[str] = field(default_factory=list[str])
    unpublished_deleted: list[str] = field(default_factory=list[str])
    reclaimed: list[str] = field(default_factory=list[str])
    kept: list[str] = field(default_factory=list[str])
    stale_claims: list[str] = field(default_factory=list[str])
    deleted_snapshots: list[str] = field(default_factory=list[str])
    failures: list[str] = field(default_factory=list[str])

    def to_json(self) -> dict[str, object]:
        data = asdict(self)
        data["started_at"] = self.started_at.isoformat()
        return data


def _referenced(artifact_id: str, pins: Iterable[Pin], now: datetime, store: ModalStore) -> bool:
    return any(
        artifact_id in pin.artifacts and pin_is_live(pin, now, skew=store.skew) for pin in pins
    )


async def reclaim_once(
    store: ModalStore,
    *,
    grace_s: float = DEFAULT_GRACE_S,
    pin_grace: timedelta = DEFAULT_PIN_GRACE,
    unpublished_after: timedelta = DEFAULT_UNPUBLISHED_AFTER,
) -> ReclaimReport:
    """One janitor pass over `store` (see the module docstring).

    Args:
        store: The store; its `idle` is the idle period.
        grace_s: How long to wait between claiming artifacts and reading the pins again.
        pin_grace: How long an ended pin is kept, for people.
        unpublished_after: How long an artifact without a record may go unwritten before it
            is deleted.
    """
    now = store.now()
    report = ReclaimReport(started_at=now)

    pin_files = await store.pin_files()
    pins: list[Pin] = []
    for pin_id, files in pin_files.items():
        pin = files.pin
        try:
            if pin.state is PinState.PENDING and now >= pin.pending_until + store.skew:
                await store.abandon(pin_id)
                report.abandoned_pins.append(pin_id)
                continue
            ended_at = files.ended_at
            if not pin_is_live(pin, now, skew=store.skew) and (
                ended_at is not None and now - ended_at >= pin_grace
            ):
                await store.delete_pin(files)
                report.deleted_pins.append(pin_id)
                continue
        except Exception as exc:
            report.failures.append(f"pin {pin_id}: {type(exc).__name__}: {exc}")
        pins.append(pin)

    uses: list[ArtifactUse] = []
    records: dict[str, ArtifactRecord] = {}
    for artifact_id in await store.artifact_ids():
        try:
            record = await store.record(artifact_id)
            if record is None:
                await _unpublished(store, artifact_id, now, unpublished_after, report)
                continue
            records[artifact_id] = record
            last = await store.last_used(artifact_id)
            uses.append(ArtifactUse(artifact_id, True, last or record.published_at))
        except Exception as exc:
            report.failures.append(f"artifact {artifact_id}: {type(exc).__name__}: {exc}")

    eligible = reclaimable(uses, pins, now, idle=store.idle, skew=store.skew)
    claimed: list[str] = []
    for artifact_id in eligible:
        try:
            if not await store.claim(artifact_id):
                report.stale_claims.append(artifact_id)
            claimed.append(artifact_id)
        except Exception as exc:
            report.failures.append(f"claiming {artifact_id}: {type(exc).__name__}: {exc}")
    if not claimed:
        return report

    await anyio.sleep(grace_s)
    pins = await store.pins()
    now = store.now()
    for artifact_id in claimed:
        try:
            last = await store.last_used(artifact_id)
            used = last is not None and now - last < store.idle
            if used or _referenced(artifact_id, pins, now, store):
                await store.unclaim(artifact_id)
                report.kept.append(artifact_id)
                continue
            await store.remove(artifact_dir(artifact_id))
            record = records[artifact_id]
            snapshot = await store.forget_snapshot(snapshot_cache_key(record.images.values()))
            if snapshot is not None:
                report.deleted_snapshots.append(snapshot)
            if await store.build_of(record.build_key) == artifact_id:
                await store.dict_pop(f"build/{record.build_key}")
            await store.unclaim(artifact_id)
            report.reclaimed.append(artifact_id)
        except Exception as exc:
            report.failures.append(f"reclaiming {artifact_id}: {type(exc).__name__}: {exc}")
    logger.info("janitor pass: %s", report.to_json())
    return report


async def _unpublished(
    store: ModalStore,
    artifact_id: str,
    now: datetime,
    unpublished_after: timedelta,
    report: ReclaimReport,
) -> None:
    """Delete an artifact with no record once nothing has been written to it for a while."""
    entries = await store.listdir(artifact_dir(artifact_id), recursive=True)
    if any(entry.path.endswith("/" + RECORD) for entry in entries):
        return  # published since the record was read
    newest = max((int(entry.mtime) for entry in entries), default=None)
    if newest is not None and now.timestamp() - newest < unpublished_after.total_seconds():
        return
    await store.remove(artifact_dir(artifact_id))
    report.unpublished_deleted.append(artifact_id)
