"""The janitor: a scheduled Lambda that cleans up after leases whatever the drivers did.

Each run terminates managed instances past their `expires-at` tag, deletes security groups that
leases created and no longer need, carries host-image cleanup forward (see below), maintains pins
and deletes the registry artifacts reclamation allows (`reclaim_artifacts`, where the installation
enables it), and, if nothing failed unexpectedly, records a heartbeat that leases check before
launching. For leases it acts on tags and expiry alone, never on which driver owns a resource.

Host-image cleanup is defined here once and also run by a failed bake and by `destroy`, so the
rules for what to delete, in what order, and when it is finished are shared. Each bake's image
record (in the records bucket, changed only by conditional writes) is the authority:

- `draft` → `published` (the bake, after validation) or `draft` → `reclaiming` (the bake's own
  cleanup, the janitor once the draft expired, or `destroy`). Exactly one of these wins; once
  reclamation wins, publication is impossible. `published` → `reclaiming` or `retaining` is
  only for `destroy`.
- A cleanup pass on a `reclaiming` record deletes everything the record names or a listing finds
  (tagged with the installation's ID and the bake's), saving newly seen IDs to the record first.
  It is safe to repeat at any point. The record becomes `reclaimed` only after a pass that found
  everything already gone, and not before its settling time: a record reclaimed from `draft` may
  have an image request outstanding, which EC2 can take a while to list, so it settles a grace
  period after reclamation began. Records are never deleted; the janitor revisits `reclaimed`
  ones for a while to catch anything that appeared late.
- A pass on a `retaining` record removes the installation's ownership tags from the image and
  its snapshots, so no installation's cleanup can select them again, then marks it `retained`.

Two rules keep this honest:

- The decision is irreversible; progress is not. Once a record leaves `draft` for reclamation,
  publication is impossible, but `reclaimed` only means cleanup looked finished. A revisit that
  finds anything to do moves the record back to `reclaiming` (with the IDs, in one write, before
  attempting anything), so it keeps being retried until it succeeds. The revisit window limits
  searching for unknown late arrivals, never retries of work already found.
- A step is finished when its outcome holds, checked with permissions it still has afterwards.
  Removing the ownership tags also removes the janitor's permission to remove them again (its
  IAM grants that only on resources carrying the installation's tag), so retention reads each
  resource's tags (describing needs no such condition) and skips resources already detached.

This module is deployed to Lambda on its own (it is the whole package), so it uses only the
standard library and boto3, and takes every name it needs from its environment, which the stack
template sets.
"""

import contextlib
import json
import logging
import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, cast

if TYPE_CHECKING:
    from mypy_boto3_ec2 import EC2Client
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_ssm import SSMClient

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_LIVE_STATES = ("pending", "running", "stopping", "stopped", "shutting-down")
# Image record states (the library spells them `names.IMAGE_*`).
DRAFT = "draft"
PUBLISHED = "published"
RECLAIMING = "reclaiming"
RECLAIMED = "reclaimed"
RETAINING = "retaining"
RETAINED = "retained"
# A conditional write that lost to a concurrent change (412, or 409 for overlapping writes), or
# whose record vanished meanwhile.
_LOST_RACE = frozenset({"PreconditionFailed", "ConditionalRequestConflict", "NoSuchKey"})
# Responses after which a write may or may not have been applied (server errors, throttling).
_TRANSIENT = frozenset(
    {
        "InternalError",
        "ServiceUnavailable",
        "SlowDown",
        "RequestTimeout",
        "RequestTimeoutException",
        "Throttling",
        "ThrottlingException",
    }
)
_WRITE_ATTEMPTS = 5


@dataclass(frozen=True)
class Settings:
    stack: str
    tag_managed: str
    tag_stack: str
    tag_lease: str
    tag_expires_at: str
    tag_created_at: str
    heartbeat_parameter: str
    orphan_grace: timedelta
    images: "ImageCleanup"
    artifacts_prefix: str = "artifacts/"
    pins_prefix: str = "pins/"
    report_key: str = "reports/reclamation.json"
    cache_ttl: timedelta = timedelta(days=7)
    pin_grace: timedelta = timedelta(days=7)
    pin_skew: timedelta = timedelta(minutes=2)
    metrics_namespace: str = "behaviors-ec2"
    reclaim_artifacts: bool = False

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> "Settings":
        return cls(
            stack=environ["STACK_NAME"],
            tag_managed=environ["TAG_MANAGED"],
            tag_stack=environ["TAG_STACK"],
            tag_lease=environ["TAG_LEASE"],
            tag_expires_at=environ["TAG_EXPIRES_AT"],
            tag_created_at=environ["TAG_CREATED_AT"],
            heartbeat_parameter=environ["HEARTBEAT_PARAMETER"],
            orphan_grace=timedelta(minutes=int(environ["ORPHAN_GRACE_MINUTES"])),
            artifacts_prefix=environ["ARTIFACT_RECORDS_PREFIX"],
            pins_prefix=environ["PIN_RECORDS_PREFIX"],
            report_key=environ["RECLAMATION_REPORT_KEY"],
            cache_ttl=timedelta(days=int(environ["CACHE_TTL_DAYS"])),
            pin_grace=timedelta(days=int(environ["PIN_GRACE_DAYS"])),
            pin_skew=timedelta(minutes=int(environ["PIN_SKEW_MINUTES"])),
            metrics_namespace=environ["METRICS_NAMESPACE"],
            reclaim_artifacts=environ.get("RECLAIM_ARTIFACTS", "") == "true",
            images=ImageCleanup(
                bucket=environ["RECORDS_BUCKET"],
                prefix=environ["IMAGE_RECORDS_PREFIX"],
                installation=environ["INSTALLATION_ID"],
                tag_installation=environ["TAG_INSTALLATION"],
                tag_bake=environ["TAG_BAKE"],
                ownership_tags=tuple(environ["OWNERSHIP_TAGS"].split(",")),
                grace=timedelta(minutes=int(environ["ORPHAN_GRACE_MINUTES"])),
                revisit=timedelta(hours=int(environ["RECLAIMED_REVISIT_HOURS"])),
            ),
        )


@dataclass(frozen=True)
class Instance:
    instance_id: str
    state: str
    launched_at: datetime
    tags: Mapping[str, str]


@dataclass(frozen=True)
class SecurityGroup:
    group_id: str
    tags: Mapping[str, str]


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def instances_to_terminate(
    instances: Iterable[Instance], now: datetime, settings: Settings
) -> list[str]:
    """Live managed instances past their expiry. One whose expiry tag is missing or unreadable
    can't be accounted for, so it gets the orphan grace period from launch and no more."""
    doomed: list[str] = []
    for instance in instances:
        if instance.state not in _LIVE_STATES or instance.state == "shutting-down":
            continue
        expires_at = _parse_time(instance.tags.get(settings.tag_expires_at))
        deadline = expires_at or instance.launched_at + settings.orphan_grace
        if now >= deadline:
            doomed.append(instance.instance_id)
    return doomed


def security_groups_to_delete(
    groups: Iterable[SecurityGroup],
    instances: Iterable[Instance],
    now: datetime,
    settings: Settings,
) -> list[str]:
    """Lease security groups whose lease has no live instance, once older than the grace period
    (a lease creates its group before launching). Groups without a lease or creation tag are
    left alone: they are not something a lease made."""
    live_leases = {
        instance.tags.get(settings.tag_lease)
        for instance in instances
        if instance.state in _LIVE_STATES
    }
    doomed: list[str] = []
    for group in groups:
        lease = group.tags.get(settings.tag_lease)
        created_at = _parse_time(group.tags.get(settings.tag_created_at))
        if lease is None or created_at is None or lease in live_leases:
            continue
        if now >= created_at + settings.orphan_grace:
            doomed.append(group.group_id)
    return doomed


def _tags(raw: Iterable[Mapping[str, Any]] | None) -> dict[str, str]:
    return {str(tag["Key"]): str(tag["Value"]) for tag in raw or ()}


def _managed_filters(settings: Settings) -> list[Any]:
    return [
        {"Name": f"tag:{settings.tag_managed}", "Values": ["true"]},
        {"Name": f"tag:{settings.tag_stack}", "Values": [settings.stack]},
    ]


def _list_instances(ec2: "EC2Client", settings: Settings) -> list[Instance]:
    instances: list[Instance] = []
    filters: list[Any] = [
        *_managed_filters(settings),
        {"Name": "instance-state-name", "Values": list(_LIVE_STATES)},
    ]
    for page in ec2.get_paginator("describe_instances").paginate(Filters=filters):
        for reservation in page.get("Reservations", []):
            for raw in reservation.get("Instances", []):
                instance_id, launched_at = raw.get("InstanceId"), raw.get("LaunchTime")
                state = raw.get("State", {}).get("Name")
                if instance_id is None or launched_at is None or state is None:
                    continue
                instances.append(
                    Instance(
                        instance_id=instance_id,
                        state=state,
                        launched_at=launched_at,
                        tags=_tags(raw.get("Tags")),
                    )
                )
    return instances


def _list_security_groups(ec2: "EC2Client", settings: Settings) -> list[SecurityGroup]:
    groups: list[SecurityGroup] = []
    for page in ec2.get_paginator("describe_security_groups").paginate(
        Filters=_managed_filters(settings)
    ):
        for raw in page.get("SecurityGroups", []):
            group_id = raw.get("GroupId")
            if group_id is not None:
                groups.append(SecurityGroup(group_id=group_id, tags=_tags(raw.get("Tags"))))
    return groups


class Outcome(StrEnum):
    """What came of deleting something. `destroy` uses the same meanings."""

    DELETED = "deleted"
    ABSENT = "absent"  # already gone: the goal is met
    BLOCKED = "blocked"  # something still uses it; worth retrying later
    FAILED = "failed"  # anything else, e.g. a permission error: needs attention


_ABSENT_CODES = frozenset(
    {
        "InvalidGroup.NotFound",
        "InvalidGroupId.NotFound",
        "InvalidAMIID.NotFound",
        "InvalidAMIID.Unavailable",
        "InvalidSnapshot.NotFound",
    }
)
# A snapshot is in use until its image is deregistered, which may be this same pass.
_BLOCKED_CODES = frozenset({"DependencyViolation", "InvalidSnapshot.InUse"})


def error_code(error: Exception) -> str | None:
    """The AWS error code of a service error, or None for one with no service reply."""
    response: Any = getattr(error, "response", None)
    if isinstance(response, dict):
        details: Any = cast(dict[str, Any], response).get("Error")
        if isinstance(details, dict):
            return str(cast(dict[str, Any], details).get("Code", ""))
    return None


def deletion_outcome(error: Exception) -> Outcome:
    """Classify the error a deletion (of a security group, image or snapshot) raised."""
    code = error_code(error)
    if code in _ABSENT_CODES:
        return Outcome.ABSENT
    if code in _BLOCKED_CODES:
        return Outcome.BLOCKED
    return Outcome.FAILED


class JanitorPassFailed(Exception):
    """Part of a pass failed unexpectedly.

    The pass did what else it could and wrote no heartbeat.
    """


# --- Host-image cleanup ------------------------------------------------------------------------


@dataclass(frozen=True)
class ImageCleanup:
    """Where an installation's image records live, and how its images are recognised.

    Attributes:
        installation: The installation's ID, unique to one creation of the stack (never reused
            when a stack of the same name is created again).
        ownership_tags: The tags that make a resource the installation's to clean up; retention
            removes them.
        grace: How long a just-requested image may go unlisted.
        revisit: How long after a record is reclaimed the janitor keeps checking for late
            arrivals.
    """

    bucket: str
    prefix: str
    installation: str
    tag_installation: str
    tag_bake: str
    ownership_tags: tuple[str, ...]
    grace: timedelta
    revisit: timedelta

    def key(self, bake_id: str) -> str:
        return f"{self.prefix}{bake_id}.json"


@dataclass(frozen=True)
class StoredRecord:
    key: str
    data: Mapping[str, Any]
    etag: str
    last_modified: datetime


class RecordContention(Exception):
    """A record kept changing under a conditional write; nothing was decided."""


class RecordBucket(Protocol):
    """Where records live; image cleanup's settings are one, and so are artifact records'."""

    @property
    def bucket(self) -> str: ...


def list_keys(s3: "S3Client", bucket: str, prefix: str) -> list[str]:
    keys: list[str] = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        keys += [item["Key"] for item in page.get("Contents", []) if "Key" in item]
    return keys


def record_keys(s3: "S3Client", cleanup: ImageCleanup) -> list[str]:
    return list_keys(s3, cleanup.bucket, cleanup.prefix)


# Every AWS call the janitor makes gets short timeouts: a few seconds to connect and to read, and
# one retry. A check before a call can't stop the call once it runs, so the reserves below are
# built from how long one call is expected to take at most (`MAX_CALL_S`, with the retry's
# backoff). It is an expectation, not a bound: the read timeout limits each wait for data, not a
# whole response, and a response body is read after the call returns. So the reserves make it
# very likely, not certain, that the report gets written: report publication is best effort.
# The safety net is elsewhere: every unit of work is idempotent and is redone by a later pass,
# the Lambda's own timeout ends a pass that overruns, and a report not rewritten reads as stale.
CONNECT_TIMEOUT_S = 2
READ_TIMEOUT_S = 5
CALL_ATTEMPTS = 2
MAX_CALL_S = CALL_ATTEMPTS * (CONNECT_TIMEOUT_S + READ_TIMEOUT_S) + 2


def client_config() -> Any:
    """The botocore configuration the janitor's clients use (see `MAX_CALL_S`)."""
    from botocore.config import Config

    return Config(
        connect_timeout=CONNECT_TIMEOUT_S,
        read_timeout=READ_TIMEOUT_S,
        retries={"mode": "standard", "total_max_attempts": CALL_ATTEMPTS},
    )


class Deadline:
    """The time a phase may use: `ok()` turns false, for good, once less than `reserve_s` is left
    (kept for what follows: a call already running, the report, ending the invocation)."""

    def __init__(self, time_left: Callable[[], float], *, reserve_s: float) -> None:
        self.time_left, self.reserve_s = time_left, reserve_s
        self.exhausted = False

    def ok(self) -> bool:
        if not self.exhausted and self.time_left() < self.reserve_s:
            self.exhausted = True
        return not self.exhausted


class OutOfTime(BaseException):
    """Raised in place of an AWS call once the running phase's deadline has passed.

    A `BaseException`, like a cancellation, so that the handlers recording a record's failure
    (`except Exception`) let it through to the phase, which records itself as incomplete. The
    check comes before the call, so nothing is half-sent; every unit of work is idempotent and is
    simply done on a later pass."""


class Budget:
    """The deadline of the phase running now, shared by every budgeted client of one pass. None
    means unbounded: host cleanup, which the heartbeat certifies, always runs (its calls are
    still bounded by `client_config`)."""

    def __init__(self) -> None:
        self.deadline: Deadline | None = None

    def check(self) -> None:
        if self.deadline is not None and not self.deadline.ok():
            raise OutOfTime

    @contextlib.contextmanager
    def phase(self, deadline: Deadline | None) -> Iterator[None]:
        previous, self.deadline = self.deadline, deadline
        try:
            yield
        finally:
            self.deadline = previous


class Budgeted:
    """A client every call of which checks the budget first, every page its paginators fetch
    included. The one path the janitor's AWS calls go through, so no call can start after its
    phase's deadline, however the code making it is written."""

    def __init__(self, client: Any, budget: Budget) -> None:
        self._client, self._budget = client, budget

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._client, name)
        budget = self._budget
        if name == "get_paginator":

            def get_paginator(operation: str) -> _BudgetedPaginator:
                return _BudgetedPaginator(attribute(operation), budget)

            return get_paginator
        if not callable(attribute):
            return attribute

        def call(*args: Any, **kwargs: Any) -> Any:
            budget.check()
            return attribute(*args, **kwargs)

        return call


class _BudgetedPaginator:
    def __init__(self, paginator: Any, budget: Budget) -> None:
        self._paginator, self._budget = paginator, budget

    def paginate(self, **kwargs: Any) -> Iterator[Any]:
        pages = iter(self._paginator.paginate(**kwargs))  # a page is fetched when asked for
        while True:
            self._budget.check()
            page = next(pages, None)
            if page is None:
                return
            yield page


@dataclass
class Scan:
    """One maintenance scan's outcome: whether it covered everything (`complete`), what failed
    (per record, or the listing itself), and the last key it listed (`last_key`; work on it may
    not have finished, so it isn't a place to resume from)."""

    name: str
    complete: bool = False
    failures: list[str] = field(default_factory=list[str])
    last_key: str = ""
    # What the scan did, recorded as it goes, so a scan stopped partway still reports it.
    done: dict[str, list[str]] = field(default_factory=dict[str, list[str]])

    def note(self, what: str, item: str) -> None:
        self.done.setdefault(what, []).append(item)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "complete": self.complete,
            "failures": list(self.failures),
            "last_key": self.last_key,
        }


def scan_objects(
    s3: "S3Client", bucket: str, prefix: str, scan: Scan
) -> Iterator[tuple[str, datetime | None]]:
    """The objects under `prefix`, a page at a time as they are consumed (S3 lists in key
    order). `scan.complete` is set only once the listing is exhausted. With a budgeted client,
    running out of time raises `OutOfTime` before the next page is fetched; a listing error
    propagates too, both to the scan's caller."""
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
    for page in pages:
        for item in page.get("Contents", []):
            key = item.get("Key")
            if key is None:
                continue
            scan.last_key = key
            yield key, item.get("LastModified")
    scan.complete = True


def read_record(s3: "S3Client", cleanup: RecordBucket, key: str) -> StoredRecord | None:
    """The record at `key`, or None if there is none (S3 reads are strongly consistent)."""
    try:
        found = s3.get_object(Bucket=cleanup.bucket, Key=key)
    except Exception as exc:
        if error_code(exc) in ("NoSuchKey", "404"):
            return None
        raise
    return StoredRecord(
        key, json.loads(found["Body"].read()), found.get("ETag", ""), found["LastModified"]
    )


# A transform of a record's data for `update_record`: the new data, the data it was given when the
# change is already there, or None to refuse.
Transform = Callable[[Mapping[str, Any]], Mapping[str, Any] | None]


def _write_unresolved(error: Exception) -> bool:
    """Whether a conditional write's outcome must be resolved by reading the record: it lost a
    race, or got no reply or a transient error (and so may have been applied). Anything else is
    a plain failure."""
    code = error_code(error)
    if code is None:
        # No service reply: a timeout or dropped connection (from botocore or its transport).
        # Any other exception is a plain failure.
        return type(error).__module__.startswith(("botocore", "urllib3")) or isinstance(
            error, (TimeoutError, ConnectionError)
        )
    return code in _LOST_RACE or code in _TRANSIENT


def create_record(s3: "S3Client", store: RecordBucket, key: str, data: Mapping[str, Any]) -> bool:
    """Write a record that must not exist yet; True if the record now holds this write's data.

    A refusal or a missing reply doesn't prove another writer won: botocore retries a write
    whose first attempt succeeded, and its own record refuses the retry. So the record is read
    back, and it is this write's if it holds this write's data, which callers make unique (an
    id). If there is no record yet, the write is tried again."""
    body = json.dumps(dict(data), sort_keys=True).encode()
    last: Exception | None = None
    for _ in range(_WRITE_ATTEMPTS):
        try:
            s3.put_object(
                Bucket=store.bucket,
                Key=key,
                Body=body,
                IfNoneMatch="*",
                ContentType="application/json",
            )
            return True
        except Exception as exc:
            if not _write_unresolved(exc):
                raise
            last = exc
        found = read_record(s3, store, key)
        if found is not None:
            return dict(found.data) == dict(data)
    raise RecordContention(f"could not create record {key} ({last})")


def replace_record(
    s3: "S3Client", store: RecordBucket, key: str, etag: str, data: Mapping[str, Any]
) -> bool:
    """Overwrite a record only if it is still the version with `etag`; True if the record now
    holds this write's (unique) data, resolved by reading back as in `create_record`."""
    body = json.dumps(dict(data), sort_keys=True).encode()
    last: Exception | None = None
    for _ in range(_WRITE_ATTEMPTS):
        try:
            s3.put_object(
                Bucket=store.bucket,
                Key=key,
                Body=body,
                IfMatch=etag,
                ContentType="application/json",
            )
            return True
        except Exception as exc:
            if not _write_unresolved(exc):
                raise
            last = exc
        found = read_record(s3, store, key)
        if found is None or found.etag != etag:
            return found is not None and dict(found.data) == dict(data)
    raise RecordContention(f"could not replace record {key} ({last})")


def update_record(
    s3: "S3Client",
    store: RecordBucket,
    key: str,
    transform: Transform,
    *,
    attempts: int = _WRITE_ATTEMPTS,
) -> dict[str, Any] | None:
    """Apply `transform` to the record by a write conditional on the record being unchanged since
    it was read.

    Returns the record as stored once it reflects the transform, or None if the transform
    refused (or there is no record). `transform` must be idempotent and self-evident: given data
    it has already changed, it returns that data unchanged. Then a write that landed but whose
    reply was lost, or that a concurrent writer overtook, is resolved by reading again and
    re-applying."""
    last: Exception | None = None
    for _ in range(attempts):
        record = read_record(s3, store, key)
        if record is None:
            return None
        updated = transform(record.data)
        if updated is None:
            return None
        if dict(updated) == dict(record.data):
            return dict(record.data)
        try:
            s3.put_object(
                Bucket=store.bucket,
                Key=key,
                Body=json.dumps(dict(updated), sort_keys=True).encode(),
                IfMatch=record.etag,
                ContentType="application/json",
            )
            return dict(updated)
        except Exception as exc:
            if not _write_unresolved(exc):
                raise
            last = exc  # lost a race, or don't know: read again
    raise RecordContention(f"record {key} kept changing ({last})")


def delete_record(s3: "S3Client", store: RecordBucket, key: str, etag: str) -> bool:
    """Delete a record only if it is still the version with `etag`: True once it is gone (by
    this delete, or already), False if it changed."""
    for _ in range(_WRITE_ATTEMPTS):
        try:
            s3.delete_object(Bucket=store.bucket, Key=key, IfMatch=etag)
            return True
        except Exception as exc:
            code = error_code(exc)
            if code == "NoSuchKey":
                return True
            if code in ("PreconditionFailed", "ConditionalRequestConflict"):
                return False
            if not _write_unresolved(exc):
                raise
    found = read_record(s3, store, key)
    if found is None:
        return True
    if found.etag == etag:
        raise RecordContention(f"could not delete record {key}")
    return False


def change_record(
    s3: "S3Client",
    cleanup: RecordBucket,
    key: str,
    sources: Iterable[str],
    changes: Mapping[str, Any],
    *,
    attempts: int = _WRITE_ATTEMPTS,
) -> dict[str, Any] | None:
    """Apply `changes` to the record if its state is one of `sources` (`update_record` with a
    set-fields transform). Returns the record as stored if it now reflects `changes` (including
    when an earlier attempt succeeded but its reply was lost), or None if it doesn't: its state
    was something else (a competing transition won), or there is no record."""
    allowed = frozenset(sources)

    def apply(data: Mapping[str, Any]) -> Mapping[str, Any] | None:
        if all(data.get(name) == value for name, value in changes.items()):
            return data
        if data.get("state") not in allowed:
            return None
        return {**data, **changes}

    return update_record(s3, cleanup, key, apply, attempts=attempts)


def reclaim(
    s3: "S3Client", cleanup: ImageCleanup, key: str, source: str, now: datetime
) -> dict[str, Any] | None:
    """Decide to reclaim a record's image: `source` → `reclaiming`, irreversibly. None if the
    record wasn't in `source` (for a draft: publication won)."""
    return change_record(
        s3,
        cleanup,
        key,
        {source},
        {"state": RECLAIMING, "reclaimed_from": source, "reclaim_started_at": now.isoformat()},
    )


@dataclass
class PassResult:
    """What one cleanup pass on one record saw and did."""

    state: str  # the record's state after the pass; "" if there is no record
    deleted: list[str] = field(default_factory=lambda: list[str]())
    blocked: list[str] = field(default_factory=lambda: list[str]())  # retry later
    failures: list[str] = field(default_factory=lambda: list[str]())  # need attention
    settles_at: datetime | None = None  # when a reclaiming record may become reclaimed

    @property
    def finished(self) -> bool:
        """Whether the record reached the end of reclamation or retention (or there is none)."""
        return self.state in (RECLAIMED, RETAINED, "")


def _image_state(ec2: "EC2Client", image_id: str) -> str:
    """An image's state, "" if EC2 no longer (or doesn't yet) know it."""
    try:
        images = ec2.describe_images(ImageIds=[image_id]).get("Images", [])
    except Exception as exc:
        if deletion_outcome(exc) is Outcome.ABSENT:
            return ""
        raise
    state = images[0].get("State", "") if images else ""
    return "" if state == "deregistered" else state


def _any_present(ec2: "EC2Client", images: set[str], snapshots: set[str]) -> bool:
    """Whether EC2 knows any of these images or snapshots."""
    if any(_image_state(ec2, image_id) for image_id in images):
        return True
    for snapshot_id in snapshots:
        try:
            if ec2.describe_snapshots(SnapshotIds=[snapshot_id]).get("Snapshots"):
                return True
        except Exception as exc:
            if deletion_outcome(exc) is not Outcome.ABSENT:
                raise
    return False


def _attempt(
    result: PassResult, resource_id: str, action: Callable[[], object], *, absent: bool = False
) -> bool:
    """Run one deletion step, recording its outcome; True if the resource is gone or went."""
    if absent:
        return True
    try:
        action()
    except Exception as exc:
        outcome = deletion_outcome(exc)
        if outcome is Outcome.ABSENT:
            return True
        if outcome is Outcome.BLOCKED:
            result.blocked.append(resource_id)
        else:
            result.failures.append(f"{resource_id}: {exc}")
        return False
    result.deleted.append(resource_id)
    return True


def _known_resources(
    ec2: "EC2Client", cleanup: ImageCleanup, record: StoredRecord
) -> tuple[set[str], set[str]]:
    """The images and snapshots the record names, plus any a listing finds for its bake."""
    images = set(record.data.get("image_ids", []))
    snapshots = set(record.data.get("snapshot_ids", []))
    filters: list[Any] = [
        {"Name": f"tag:{cleanup.tag_installation}", "Values": [cleanup.installation]},
        {"Name": f"tag:{cleanup.tag_bake}", "Values": [record.data.get("bake_id", "")]},
    ]
    for image in ec2.describe_images(Owners=["self"], Filters=filters).get("Images", []):
        images.add(image.get("ImageId", ""))
        for mapping in image.get("BlockDeviceMappings", []):
            snapshots.add(mapping.get("Ebs", {}).get("SnapshotId", ""))
    for snapshot in ec2.describe_snapshots(OwnerIds=["self"], Filters=filters).get("Snapshots", []):
        snapshots.add(snapshot.get("SnapshotId", ""))
    return images - {""}, snapshots - {""}


def cleanup_pass(
    ec2: "EC2Client", s3: "S3Client", cleanup: ImageCleanup, key: str, now: datetime
) -> PassResult:
    """One repeatable pass of whatever cleanup the record at `key` calls for (none for draft,
    published or retained records)."""
    record = read_record(s3, cleanup, key)
    if record is None:
        return PassResult("")
    state = record.data.get("state", "")
    if state == RECLAIMED:
        reclaimed_at = _parse_time(record.data.get("reclaimed_at"))
        if reclaimed_at is None or now >= reclaimed_at + cleanup.revisit:
            return PassResult(state)
    elif state not in (RECLAIMING, RETAINING):
        return PassResult(state)
    images, snapshots = _known_resources(ec2, cleanup, record)
    new = (images - set(record.data.get("image_ids", []))) | (
        snapshots - set(record.data.get("snapshot_ids", []))
    )
    ids = {"image_ids": sorted(images), "snapshot_ids": sorted(snapshots)}
    if state == RECLAIMED:
        # Found work reopens the record, with the IDs, in one write before anything is
        # attempted: once reclaiming, it is retried whatever happens next, past any deadline.
        # New IDs are work in themselves; otherwise, known resources that exist again.
        if not (new or _any_present(ec2, images, snapshots)):
            return PassResult(state)
        reopened = change_record(
            s3,
            cleanup,
            key,
            {RECLAIMED},
            {"state": RECLAIMING, "reopened_at": now.isoformat(), **ids},
        )
        if reopened is None:
            return PassResult(state)  # the record changed meanwhile; the next pass rereads
        state = RECLAIMING
    elif new:
        # Saved before acting, so whatever happens next, the next pass knows them.
        if change_record(s3, cleanup, key, {state}, ids) is None:
            return PassResult(state)  # the record changed meanwhile; the next pass rereads
    result = PassResult(state)
    if state == RETAINING:
        return _retain(ec2, s3, cleanup, key, images | snapshots, now, result, record)
    # Images before snapshots: an image's snapshots can't go while it is registered.
    for image_id in sorted(images):
        image_state = _image_state(ec2, image_id)
        if image_state == "pending":
            result.blocked.append(image_id)
            continue
        _attempt(
            result,
            image_id,
            lambda: ec2.deregister_image(ImageId=image_id),
            absent=not image_state,
        )
    for snapshot_id in sorted(snapshots):
        _attempt(result, snapshot_id, lambda: ec2.delete_snapshot(SnapshotId=snapshot_id))
    started = _parse_time(record.data.get("reclaim_started_at")) or record.last_modified
    result.settles_at = started + (
        cleanup.grace if record.data.get("reclaimed_from") == DRAFT else timedelta()
    )
    quiet = not (new or result.deleted or result.blocked or result.failures)
    if quiet and now >= result.settles_at:
        done = change_record(
            s3, cleanup, key, {RECLAIMING}, {"state": RECLAIMED, "reclaimed_at": now.isoformat()}
        )
        if done is not None:
            result.state = RECLAIMED
    return result


def _ownership(ec2: "EC2Client", cleanup: ImageCleanup, resource_id: str) -> str | None:
    """The installation tag a resource carries ("" for none), or None if EC2 doesn't know it."""
    try:
        if resource_id.startswith("snap-"):
            found = ec2.describe_snapshots(SnapshotIds=[resource_id]).get("Snapshots", [])
        else:
            found = ec2.describe_images(ImageIds=[resource_id]).get("Images", [])
    except Exception as exc:
        if deletion_outcome(exc) is Outcome.ABSENT:
            return None
        raise
    if not found:
        return None
    return _tags(found[0].get("Tags")).get(cleanup.tag_installation, "")


def _retain(
    ec2: "EC2Client",
    s3: "S3Client",
    cleanup: ImageCleanup,
    key: str,
    resources: set[str],
    now: datetime,
    result: PassResult,
    record: StoredRecord,
) -> PassResult:
    """Detach the record's image and snapshots from the installation (remove its ownership tags),
    then mark the record retained. A resource is done once it no longer carries the
    installation's tag, which is checked first: once detached, this installation may not untag it
    again. A denial for a resource that still reads as ours is retried for a grace period (the
    tag read can lag an earlier pass's removal), and is a failure after that."""
    untag: list[Any] = [{"Key": tag} for tag in cleanup.ownership_tags]
    started = _parse_time(record.data.get("retain_started_at")) or record.last_modified
    for resource_id in sorted(resources):
        if _ownership(ec2, cleanup, resource_id) != cleanup.installation:
            continue  # detached already, or gone: the outcome holds
        try:
            ec2.delete_tags(Resources=[resource_id], Tags=untag)
        except Exception as exc:
            if deletion_outcome(exc) is Outcome.ABSENT:
                continue
            if _ownership(ec2, cleanup, resource_id) != cleanup.installation:
                continue
            if error_code(exc) == "UnauthorizedOperation" and now < started + cleanup.grace:
                result.blocked.append(resource_id)
            else:
                result.failures.append(f"untagging {resource_id}: {exc}")
    if result.failures or result.blocked:
        return result
    done = change_record(
        s3, cleanup, key, {RETAINING}, {"state": RETAINED, "retained_at": now.isoformat()}
    )
    if done is not None:
        result.state = RETAINED
    return result


def _image_cleanup(
    ec2: "EC2Client",
    s3: "S3Client",
    settings: Settings,
    now: datetime,
    scan: Scan,
) -> dict[str, Any]:
    """Claim expired drafts, and carry every unfinished record's cleanup forward."""
    cleanup = settings.images
    failures = scan.failures
    claimed: list[str] = []
    passes: dict[str, Any] = {}
    for key, _ in scan_objects(s3, cleanup.bucket, cleanup.prefix, scan):
        try:
            record = read_record(s3, cleanup, key)
            if record is None:
                continue  # deleted since the listing (only `destroy` deletes records)
            state = record.data.get("state")
            if state == DRAFT:
                expires_at = _parse_time(record.data.get("expires_at"))
                if now < (expires_at or record.last_modified + settings.orphan_grace):
                    continue
                if reclaim(s3, cleanup, key, DRAFT, now) is not None:
                    claimed.append(key)
            elif state not in (RECLAIMING, RECLAIMED, RETAINING):
                continue
            result = cleanup_pass(ec2, s3, cleanup, key, now)
            if result.deleted or result.blocked or result.failures or result.state != state:
                passes[key] = {
                    "state": result.state,
                    "deleted": result.deleted,
                    "blocked": result.blocked,
                }
            failures += [f"{key}: {failure}" for failure in result.failures]
        except Exception as exc:
            failures.append(f"{key}: {exc}")
    return {"claimed": claimed, "passes": passes}


def fail_stale_writers(s3: "S3Client", settings: Settings, now: datetime, scan: Scan) -> list[str]:
    """Registry artifacts still `writing` past their `writing_until`: fail them, so their writer
    (stalled, or gone) can no longer publish them, and a later build of the same unit proceeds.
    The writer's publication is a conditional write on the same record, so exactly one wins."""
    failed = scan.done.setdefault("failed", [])
    store = settings.images  # the records bucket
    for key, _ in scan_objects(s3, store.bucket, settings.artifacts_prefix, scan):
        try:
            record = read_record(s3, store, key)
            if record is None or record.data.get("state") != "writing":
                continue
            until = _parse_time(record.data.get("writing_until"))
            if until is None or now < until:
                continue
            done = change_record(
                s3,
                store,
                key,
                {"writing"},
                {
                    "state": "failed",
                    "failed_at": now.isoformat(),
                    "reason": "its writer ran past writing_until",
                },
            )
            if done is not None:
                failed.append(key)
        except Exception as exc:
            scan.failures.append(f"{key}: {exc}")
    return failed


# --- pins and reclamation ------------------------------------------------------------------------

# Pin states (the library spells them `names.PIN_*`).
PIN_PENDING = "pending"
PIN_ACTIVE = "active"
PIN_ABANDONED = "abandoned"
PIN_RELEASED = "released"
_IMAGE_SIZE_NOTE = (
    "image sizes are estimates of what each artifact's images take: ECR shares layers within a "
    "repository, so deleting an image can free much less"
)


def _pin_key(settings: Settings, pin_id: str) -> str:
    return f"{settings.pins_prefix}{pin_id}/record.json"


def pin_is_live(data: Mapping[str, Any], now: datetime, settings: Settings) -> bool:
    """Whether a pin still keeps its artifacts: pending (until abandoned), or active and not
    past its expiry plus the clock-skew margin. The other states are terminal."""
    state = data.get("state")
    if state == PIN_PENDING:
        return True
    if state != PIN_ACTIVE:
        return False
    expires_at = _parse_time(data.get("expires_at"))
    return expires_at is None or now < expires_at + settings.pin_skew


class _PinLiveness:
    """Pin liveness, read from pin records once per pass. A pin not seen yet is read when asked
    about: a pin's record is created before it acquires anything, so a pin id found in an
    artifact's references has a record, unless the pin was deleted (which only happens to
    terminal pins). Terminal pins never become live again, so a "not live" answer stays true.
    A read that can't be made in time raises `OutOfTime` (from the budgeted client), so a pin
    is never taken for dead unread."""

    def __init__(self, s3: "S3Client", settings: Settings, now: datetime) -> None:
        self._s3, self._settings, self._now = s3, settings, now
        self._known: dict[str, bool] = {}

    def live(self, pin_id: str) -> bool:
        if pin_id not in self._known:
            record = read_record(self._s3, self._settings.images, _pin_key(self._settings, pin_id))
            self._known[pin_id] = record is not None and pin_is_live(
                record.data, self._now, self._settings
            )
        return self._known[pin_id]

    def note(self, pin_id: str, data: Mapping[str, Any]) -> None:
        self._known[pin_id] = pin_is_live(data, self._now, self._settings)


def pins_pass(
    s3: "S3Client",
    settings: Settings,
    now: datetime,
    liveness: _PinLiveness,
    scan: Scan,
) -> dict[str, list[str]]:
    """Abandon pending pins past their deadline (plus the skew margin: a driver stops completing
    before the deadline minus it), and delete pins that ended more than the grace period ago,
    their files first and the record last, so an interrupted deletion is resumed by the next
    pass. Files under a pin with no record, older than the grace period, are deleted too.

    Pins are handled one at a time as the listing pages in: a pin's files are adjacent in key
    order, so each pin is complete when the next one's first key arrives."""
    abandoned = scan.done.setdefault("abandoned", [])
    deleted = scan.done.setdefault("deleted", [])
    current: str | None = None
    files: list[tuple[str, datetime | None]] = []
    for key, modified in scan_objects(s3, settings.images.bucket, settings.pins_prefix, scan):
        pin_id = key[len(settings.pins_prefix) :].split("/", 1)[0]
        if pin_id != current:
            if current is not None:
                _maintain_pin(s3, settings, now, liveness, current, files, abandoned, deleted, scan)
            current, files = pin_id, []
        files.append((key, modified))
    if current is not None and scan.complete:
        _maintain_pin(s3, settings, now, liveness, current, files, abandoned, deleted, scan)
    return {"abandoned": abandoned, "deleted": deleted}


def _maintain_pin(
    s3: "S3Client",
    settings: Settings,
    now: datetime,
    liveness: _PinLiveness,
    pin_id: str,
    files: list[tuple[str, datetime | None]],
    abandoned: list[str],
    deleted: list[str],
    scan: Scan,
) -> None:
    store = settings.images
    record_key = _pin_key(settings, pin_id)
    try:
        record = read_record(s3, store, record_key)
        if record is None:
            stale = [k for k, m in files if m is not None and now - m >= settings.pin_grace]
            for key in stale:
                s3.delete_object(Bucket=store.bucket, Key=key)
            if stale:
                deleted.append(pin_id)
            return
        data = record.data
        deadline = _parse_time(data.get("pending_until"))
        if (
            data.get("state") == PIN_PENDING
            and deadline is not None
            and now >= deadline + settings.pin_skew
        ):

            def abandon(current: Mapping[str, Any]) -> Mapping[str, Any] | None:
                if current.get("state") == PIN_ABANDONED:
                    return current
                if current.get("state") != PIN_PENDING:
                    return None  # it completed meanwhile
                return {**current, "state": PIN_ABANDONED, "ended_at": now.isoformat()}

            updated = update_record(s3, store, record_key, abandon)
            if updated is not None and updated.get("state") == PIN_ABANDONED:
                abandoned.append(pin_id)
                liveness.note(pin_id, updated)
                return  # its record changed: deleted on a later pass, past the grace
        liveness.note(pin_id, data)
        if pin_is_live(data, now, settings):
            return
        ended = _parse_time(data.get("ended_at")) or _parse_time(data.get("expires_at"))
        if ended is None or now - ended < settings.pin_grace:
            return
        for key, _ in files:
            if key != record_key:
                s3.delete_object(Bucket=store.bucket, Key=key)
        if delete_record(s3, store, record_key, record.etag):
            deleted.append(pin_id)
    except Exception as exc:
        scan.failures.append(f"pin {pin_id}: {exc}")


def clean_references(
    s3: "S3Client",
    settings: Settings,
    liveness: _PinLiveness,
    scan: Scan,
) -> list[str]:
    """Remove pins that no longer keep anything from artifacts' references. Only pins found not
    live are removed, and only those: references added meanwhile stay."""
    store = settings.images
    cleaned = scan.done.setdefault("cleaned", [])
    for key, _ in scan_objects(s3, store.bucket, settings.artifacts_prefix, scan):
        try:
            record = read_record(s3, store, key)
            if record is None:
                continue
            references = [str(p) for p in record.data.get("references", [])]
            dead = {pin_id for pin_id in references if not liveness.live(pin_id)}
            if not dead:
                continue

            def drop(current: Mapping[str, Any], dead: set[str] = dead) -> Mapping[str, Any]:
                kept = [p for p in current.get("references", []) if p not in dead]
                if kept == list(current.get("references", [])):
                    return current
                return {**current, "references": kept}

            if update_record(s3, store, key, drop) is not None:
                cleaned.append(key)
        except Exception as exc:
            scan.failures.append(f"references of {key}: {exc}")
    return cleaned


def _last_use(data: Mapping[str, Any]) -> datetime | None:
    """An artifact's last recorded use: its last acquisition or touch, else its publication;
    for a failed artifact, when it failed. None when the record has none of them."""
    if data.get("state") == "failed":
        return _parse_time(data.get("failed_at")) or _parse_time(data.get("created_at"))
    return _parse_time(data.get("last_acquired_at")) or _parse_time(data.get("published_at"))


def artifact_reclaimable(
    data: Mapping[str, Any], now: datetime, settings: Settings, liveness: "_PinLiveness"
) -> bool:
    """Whether an artifact record allows deleting the artifact now: `published` (or `failed`),
    its last use older than the cache TTL, and no live pin among its references. The rule of
    `hosts/retention.py`'s `is_reclaimable`, which this module (deployed on its own) can't
    import."""
    if data.get("state") not in ("published", "failed"):
        return False
    last = _last_use(data)
    if last is None or now - last < settings.cache_ttl:
        return False
    return not any(liveness.live(str(p)) for p in data.get("references", []))


def reclaim_artifacts(
    s3: "S3Client",
    ecr: Any,
    settings: Settings,
    now: datetime,
    liveness: "_PinLiveness",
    scan: Scan,
) -> list[str]:
    """Delete every artifact reclamation allows: its repository, and then its record becomes
    `reclaimed`.

    Each artifact is decided by a conditional write on its own record, `published` (or `failed`)
    → `reclaiming`, made only if the version read is still the record, and only if that version
    allows it (`artifact_reclaimable`). A driver's pin acquires an artifact, and a driver's use
    touches it, by conditional writes on the same record that require `published`. So exactly
    one wins: a pin or use that lands first changes the record and this write fails (the
    artifact is judged again on the next pass); once this write lands, the pin is refused and
    the use is a miss, so the driver builds again. `reclaiming` is irreversible, and a pass
    that finds one (its predecessor stopped partway) finishes it. Records are kept, `reclaimed`,
    so hints that name them read as misses."""
    store = settings.images
    reclaimed = scan.done.setdefault("reclaimed", [])
    for key, _ in scan_objects(s3, store.bucket, settings.artifacts_prefix, scan):
        try:
            record = read_record(s3, store, key)
            if record is None:
                continue
            data = record.data
            if data.get("state") != "reclaiming":
                if not artifact_reclaimable(data, now, settings, liveness):
                    continue
                decided = {
                    **data,
                    "state": "reclaiming",
                    "reclaimed_from": data.get("state"),
                    "reclaim_started_at": now.isoformat(),
                }
                if not replace_record(s3, store, key, record.etag, decided):
                    continue  # it changed since it was read: judged again next pass
                data = decided
            repository = str(data.get("repository") or "")
            if repository:
                try:
                    ecr.delete_repository(repositoryName=repository, force=True)
                except Exception as exc:
                    if error_code(exc) != "RepositoryNotFoundException":
                        raise
            done = change_record(
                s3,
                store,
                key,
                {"reclaiming"},
                {"state": "reclaimed", "reclaimed_at": now.isoformat()},
            )
            if done is not None:
                reclaimed.append(str(data.get("artifact_id", key)))
        except Exception as exc:  # running out of time (`OutOfTime`) is not an Exception
            scan.failures.append(f"reclaiming {key}: {type(exc).__name__}: {exc}"[:500])
    return reclaimed


def reclamation_report(
    s3: "S3Client",
    ecr: Any,
    settings: Settings,
    now: datetime,
    *,
    maintenance: list[dict[str, Any]],
    sizing: Deadline | None = None,
) -> dict[str, Any]:
    """What reclamation would take now, written to `settings.report_key`. It changes no record:
    deletion is `reclaim_artifacts`, earlier in the same pass where the installation enables it,
    so then the report lists what is still eligible (what became so meanwhile, or what failed).

    An artifact is eligible when it is `published`, no live pin references it, and its last use
    (`last_acquired_at`, else `published_at`; with neither it is never eligible) is older than
    the cache TTL. An artifact whose record or any of whose pins can't be read is listed as
    `uncertain`, never eligible. `failed` artifacts are listed too, with what reached their
    repository.

    The report is an advisory inventory, a snapshot: a driver may acquire or pin an artifact
    right after the scan, so nothing is ever deleted on its word. Deletion decides per artifact,
    at the time, by a conditional write on that artifact's own record. What the report records is
    whether the inventory is complete (`inventory_complete`, with `incomplete_because`): only when
    its scan covered every artifact (`complete`), nothing is uncertain, and this pass's
    maintenance (`maintenance`, one result per scan) completed without failures. A reader must
    also check `generated_at`: a report that couldn't be rewritten stays as it was.

    With budgeted clients the scan stops when its phase runs out of time (the report is then
    incomplete, so not safe), and image sizes stop earlier still, at `sizing`."""
    store = settings.images
    liveness = _PinLiveness(s3, settings, now)
    eligible: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    uncertain: list[dict[str, Any]] = []
    scan = Scan("report")
    sizing = sizing or Deadline(lambda: float("inf"), reserve_s=0)
    try:
        for key, _ in scan_objects(s3, store.bucket, settings.artifacts_prefix, scan):
            try:
                record = read_record(s3, store, key)
                if record is None:
                    continue
                data = record.data
                entry = {
                    "artifact_id": data.get("artifact_id"),
                    "origin": data.get("origin"),
                    "repository": data.get("repository"),
                }
                if data.get("state") == "failed":
                    failed.append(
                        {**entry, "estimated_image_bytes": _image_bytes(ecr, data, sizing)}
                    )
                    continue
                if data.get("state") != "published":
                    continue
                last = _parse_time(data.get("last_acquired_at")) or _parse_time(
                    data.get("published_at")
                )
                if last is None or now - last < settings.cache_ttl:
                    continue
                if any(liveness.live(str(p)) for p in data.get("references", [])):
                    continue
                eligible.append(
                    {
                        **entry,
                        "last_used_at": last.isoformat(),
                        "estimated_image_bytes": _image_bytes(ecr, data, sizing),
                    }
                )
            except Exception as exc:
                uncertain.append({"key": key, "error": f"{type(exc).__name__}: {exc}"[:300]})
    except OutOfTime:
        scan.complete = False  # stopped partway: not every artifact was judged
    except Exception as exc:
        scan.failures.append(f"listing artifacts: {type(exc).__name__}: {exc}")
    incomplete: list[str] = []
    for result in maintenance:
        if result["failures"]:
            incomplete.append(f"maintenance scan {result['name']} failed")
        elif not result["complete"]:
            incomplete.append(f"maintenance scan {result['name']} didn't finish")
    if scan.failures:
        incomplete.append("the report's own scan failed")
    elif not scan.complete:
        incomplete.append("the report's scan didn't finish")
    if uncertain:
        incomplete.append(f"{len(uncertain)} artifact(s) couldn't be assessed")
    report = {
        "generated_at": now.isoformat(),
        "mode": "delete" if settings.reclaim_artifacts else "report",
        "inventory_complete": not incomplete,
        "incomplete_because": incomplete,
        "complete": scan.complete and not scan.failures,
        "scan": scan.as_dict(),
        "maintenance": maintenance,
        "cache_ttl_days": settings.cache_ttl.days,
        "eligible": eligible,
        "uncertain": uncertain,
        "failed": failed,
        "estimated_image_bytes": {
            "eligible": sum(e["estimated_image_bytes"] or 0 for e in eligible),
            "failed": sum(e["estimated_image_bytes"] or 0 for e in failed),
        },
        "note": _IMAGE_SIZE_NOTE,
    }
    write_report(s3, settings, report)
    return report


def write_report(s3: Any, settings: Settings, report: Mapping[str, Any]) -> None:
    """Write the report; with a budgeted client, in the time reserved for exactly this."""
    budget: Budget | None = getattr(s3, "_budget", None)
    with budget.phase(None) if budget is not None else contextlib.nullcontext():
        s3.put_object(
            Bucket=settings.images.bucket,
            Key=settings.report_key,
            Body=json.dumps(report, sort_keys=True, indent=2).encode(),
            ContentType="application/json",
        )


def _image_bytes(ecr: Any, data: Mapping[str, Any], deadline: Deadline) -> int | None:
    """The total size ECR reports for the artifact's images, or None when it can't be told.

    An artifact that recorded its images (published) is measured by their digests. One that
    didn't (a writer that failed partway records none) is measured by everything that reached its
    own repository, since build and import artifacts each have one; None if the repository is
    gone, or when `deadline` (earlier than the report's own) has passed: sizes are estimates, and
    the report comes first. It is checked before every request."""
    repository = data.get("repository")
    if not repository:
        return None
    images = cast(Mapping[str, Mapping[str, Any]], data.get("images", {}))
    digests = [str(image.get("digest")) for image in images.values() if image.get("digest")]
    if not deadline.ok():
        return None
    try:
        if digests:
            found = ecr.describe_images(
                repositoryName=repository, imageIds=[{"imageDigest": d} for d in digests]
            )
            details = list(found.get("imageDetails", []))
        else:
            details = []
            pages = iter(ecr.get_paginator("describe_images").paginate(repositoryName=repository))
            while True:
                if not deadline.ok():
                    return None
                page = next(pages, None)
                if page is None:
                    break
                details += page.get("imageDetails", [])
    except Exception as exc:
        if error_code(exc) in ("RepositoryNotFoundException", "ImageNotFoundException"):
            return None
        raise
    return sum(int(detail.get("imageSizeInBytes", 0)) for detail in details)


def run(
    ec2: "EC2Client",
    ssm: "SSMClient",
    s3: "S3Client",
    settings: Settings,
    now: datetime,
    *,
    ecr: Any = None,
    time_left: Callable[[], float] = lambda: float("inf"),
) -> dict[str, Any]:
    """One janitor pass, in three phases; returns what it did, for the log.

    1. **Host cleanup** (instances past their expiry, orphaned security groups). The heartbeat
       certifies exactly this, the backstop leases rely on, so it is written only when this
       phase had no unexpected failure; leases refuse to start once it is stale.
    2. **Maintenance** (host-image records, stale artifact writers, pins and references, and,
       where `settings.reclaim_artifacts`, deleting reclaimable artifacts), with its own status
       and a time budget. Its failures never hold back the heartbeat: they pause
       reclamation (the report says so) and fail the invocation at the end, which alarms.
    3. **The reclamation report** (with `ecr`), advisory and best effort, in the time left (see
       `MAX_CALL_S`); a report that couldn't be rewritten reads as stale.

    Any unexpected failure raises `JanitorPassFailed` after the rest of the pass, which makes the
    invocation an error (alarmed, and recorded by the failure destination)."""
    instances = _list_instances(ec2, settings)
    terminate = instances_to_terminate(instances, now, settings)
    if terminate:
        ec2.terminate_instances(InstanceIds=terminate)
    failures: list[str] = []

    def delete_each(
        resource_ids: list[str], delete: Callable[[str], object]
    ) -> dict[str, list[str]]:
        outcomes: dict[str, list[str]] = {outcome.value: [] for outcome in Outcome}
        for resource_id in resource_ids:
            try:
                delete(resource_id)
                outcomes[Outcome.DELETED].append(resource_id)
            except Exception as exc:
                outcome = deletion_outcome(exc)
                outcomes[outcome].append(resource_id)
                if outcome is Outcome.FAILED:
                    failures.append(f"deleting {resource_id}: {exc}")
        return outcomes

    groups = security_groups_to_delete(
        _list_security_groups(ec2, settings), instances, now, settings
    )
    summary: dict[str, Any] = {
        "terminated": terminate,
        "security_groups": delete_each(
            groups, lambda group_id: ec2.delete_security_group(GroupId=group_id)
        ),
    }
    if failures:
        logger.error(json.dumps({**summary, "failures": failures}))
        raise JanitorPassFailed("host cleanup: " + "; ".join(failures))
    ssm.put_parameter(
        Name=settings.heartbeat_parameter, Value=now.isoformat(), Type="String", Overwrite=True
    )

    # Maintenance: correctness of records, never availability of hosts. Every AWS call from here
    # on goes through budgeted clients, so none starts after its phase's deadline; every scan
    # gets a result, whatever happens to it, and the report is attempted regardless.
    budget = Budget()
    s3_b: Any = Budgeted(s3, budget)
    ec2_b: Any = Budgeted(ec2, budget)
    ecr_b: Any = Budgeted(ecr, budget) if ecr is not None else None
    liveness = _PinLiveness(s3_b, settings, now)
    scans: list[Scan] = []
    maintenance_reserve = MAINTENANCE_RESERVE_S if ecr is not None else 2 * MAX_CALL_S

    def maintain(name: str, work: Callable[[Scan], Any]) -> None:
        scan = Scan(name)
        scans.append(scan)
        try:
            summary[name] = work(scan)
        except OutOfTime:
            scan.complete = False  # stopped where its time ran out; resumed by a later pass
            summary[name] = scan.done
        except Exception as exc:
            scan.failures.append(f"{name}: {type(exc).__name__}: {exc}")

    with budget.phase(Deadline(time_left, reserve_s=maintenance_reserve)):
        maintain("images", lambda scan: _image_cleanup(ec2_b, s3_b, settings, now, scan))
        maintain("stale_writers", lambda scan: fail_stale_writers(s3_b, settings, now, scan))
        maintain("pins", lambda scan: pins_pass(s3_b, settings, now, liveness, scan))
        maintain("references", lambda scan: clean_references(s3_b, settings, liveness, scan))
        if settings.reclaim_artifacts and ecr_b is not None:
            maintain(
                "artifacts",
                lambda scan: reclaim_artifacts(s3_b, ecr_b, settings, now, liveness, scan),
            )
    maintenance = [scan.as_dict() for scan in scans]
    summary["maintenance"] = maintenance
    problems = [failure for scan in scans for failure in scan.failures]
    emit_maintenance_metrics(settings, scans, now)

    if ecr_b is not None:
        try:
            with budget.phase(Deadline(time_left, reserve_s=REPORT_RESERVE_S)):
                report = reclamation_report(
                    s3_b,
                    ecr_b,
                    settings,
                    now,
                    maintenance=maintenance,
                    sizing=Deadline(time_left, reserve_s=REPORT_RESERVE_S + _SIZING_EARLIER_S),
                )
            summary["reclamation_report"] = {
                "inventory_complete": report["inventory_complete"],
                "incomplete_because": report["incomplete_because"],
            }
        except Exception as exc:
            # The previous report stays; readers see it is stale by its `generated_at`.
            problems.append(f"writing the reclamation report: {type(exc).__name__}: {exc}")
    if problems:
        logger.error(json.dumps({**summary, "failures": problems}))
        raise JanitorPassFailed("maintenance: " + "; ".join(problems))
    return summary


METRIC_INCOMPLETE_PHASES = "IncompleteMaintenancePhases"
METRIC_PHASE_INCOMPLETE = "MaintenancePhaseIncomplete"


def emit_maintenance_metrics(
    settings: Settings, scans: list[Scan], now: datetime, out: Callable[[str], None] = print
) -> None:
    """Record which maintenance phases didn't finish, as CloudWatch metrics in the Embedded
    Metric Format: JSON lines on standard output, which CloudWatch turns into metrics from the
    janitor's log group (no API call, and no permission, needed). The stall alarm watches the
    count, per CloudWatch period (it evaluates periods, not invocations): it fires when some
    phase, not necessarily the same one, was incomplete in each of three 5-minute periods. The
    per-phase metric, the janitor's logs and `doctor` say which phase. An incomplete pass now and
    then is normal; one period after another means maintenance is falling behind."""
    timestamp = int(now.timestamp() * 1000)

    def line(dimensions: dict[str, str], name: str, value: int) -> str:
        return json.dumps(
            {
                "_aws": {
                    "Timestamp": timestamp,
                    "CloudWatchMetrics": [
                        {
                            "Namespace": settings.metrics_namespace,
                            "Dimensions": [list(dimensions)],
                            "Metrics": [{"Name": name, "Unit": "Count"}],
                        }
                    ],
                },
                **dimensions,
                name: value,
            }
        )

    incomplete = [scan for scan in scans if not scan.complete]
    out(line({"Stack": settings.stack}, METRIC_INCOMPLETE_PHASES, len(incomplete)))
    for scan in scans:
        out(
            line(
                {"Stack": settings.stack, "Phase": scan.name},
                METRIC_PHASE_INCOMPLETE,
                0 if scan.complete else 1,
            )
        )


# The reserves, from the end of the invocation backwards. Each phase stops starting calls while
# its reserve is left; a call it started just before may still run `MAX_CALL_S`.
#
# - The report's scan stops while there is time for its last call to finish and for writing
#   the report (one more call), with a margin.
# - Maintenance stops while there is time for its last call, a minimum of report work, and
#   the report's reserve.
# - Image sizes, estimates only, stop some time before the report's scan does.
REPORT_RESERVE_S = 2 * MAX_CALL_S + 2.0
_REPORT_WORK_S = 15.0
MAINTENANCE_RESERVE_S = MAX_CALL_S + _REPORT_WORK_S + REPORT_RESERVE_S
_SIZING_EARLIER_S = 10.0


def handle(event: object, context: object) -> dict[str, Any]:
    """The Lambda entry point."""
    import boto3

    settings = Settings.from_environment(os.environ)
    config = client_config()  # every call bounded (`MAX_CALL_S`)
    ec2 = cast("EC2Client", boto3.client("ec2", config=config))  # pyright: ignore[reportUnknownMemberType]
    ssm = cast("SSMClient", boto3.client("ssm", config=config))  # pyright: ignore[reportUnknownMemberType]
    s3 = cast("S3Client", boto3.client("s3", config=config))  # pyright: ignore[reportUnknownMemberType]
    ecr = boto3.client("ecr", config=config)  # pyright: ignore[reportUnknownMemberType]
    remaining: Callable[[], int] = getattr(context, "get_remaining_time_in_millis", lambda: 60_000)
    summary = run(
        ec2, ssm, s3, settings, datetime.now(UTC), ecr=ecr, time_left=lambda: remaining() / 1000
    )
    logger.info(json.dumps(summary))
    return summary
