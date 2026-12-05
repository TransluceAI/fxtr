"""The janitor's decisions: what it terminates and deletes, and what it leaves alone."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

from behaviors.rollouts.agents.ec2 import deploy, janitor, names

from .fake_images import FakeImages
from .fake_s3 import FakeS3

NOW = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
SETTINGS = janitor.Settings(
    stack="behaviors-ec2",
    tag_managed=names.TAG_MANAGED,
    tag_stack=names.TAG_STACK,
    tag_lease=names.TAG_LEASE,
    tag_expires_at=names.TAG_EXPIRES_AT,
    tag_created_at=names.TAG_CREATED_AT,
    heartbeat_parameter="/behaviors-ec2/janitor-heartbeat",
    orphan_grace=timedelta(minutes=30),
    images=deploy.image_cleanup("records", "installation-1"),
)
CLEANUP = SETTINGS.images


def _instance(
    instance_id: str,
    *,
    expires: datetime | None = None,
    launched: datetime = NOW - timedelta(hours=1),
    state: str = "running",
    lease: str = "lease-1",
) -> janitor.Instance:
    tags = {names.TAG_LEASE: lease}
    if expires is not None:
        tags[names.TAG_EXPIRES_AT] = expires.isoformat()
    return janitor.Instance(instance_id, state, launched, tags)


def test_instances_are_terminated_once_their_fixed_expiry_passes() -> None:
    instances = [
        _instance("expired", expires=NOW - timedelta(seconds=1)),
        _instance("current", expires=NOW + timedelta(minutes=5)),
        _instance("already-going", expires=NOW - timedelta(hours=1), state="shutting-down"),
    ]
    assert janitor.instances_to_terminate(instances, NOW, SETTINGS) == ["expired"]


def test_an_instance_without_a_readable_expiry_gets_the_grace_period_from_launch() -> None:
    young = _instance("young", launched=NOW - timedelta(minutes=10))
    old = _instance("old", launched=NOW - timedelta(minutes=31))
    garbled = janitor.Instance(
        "garbled", "running", NOW - timedelta(hours=2), {names.TAG_EXPIRES_AT: "soon"}
    )
    assert janitor.instances_to_terminate([young, old, garbled], NOW, SETTINGS) == [
        "old",
        "garbled",
    ]


def _group(group_id: str, *, lease: str | None, created: datetime | None) -> janitor.SecurityGroup:
    tags: dict[str, str] = {}
    if lease is not None:
        tags[names.TAG_LEASE] = lease
    if created is not None:
        tags[names.TAG_CREATED_AT] = created.isoformat()
    return janitor.SecurityGroup(group_id, tags)


def test_a_lease_group_is_deleted_only_when_its_lease_has_nothing_running() -> None:
    old = NOW - timedelta(hours=1)
    groups = [
        _group("in-use", lease="lease-1", created=old),
        _group("orphaned", lease="lease-2", created=old),
        _group("just-made", lease="lease-3", created=NOW - timedelta(minutes=5)),
        _group("not-a-lease-group", lease=None, created=old),
    ]
    instances = [
        _instance("i-1", lease="lease-1"),
        _instance("i-2", lease="lease-2", state="terminated"),
    ]
    assert janitor.security_groups_to_delete(groups, instances, NOW, SETTINGS) == ["orphaned"]


class _Ec2:
    """One expired lease's security group per scripted deletion error code ('' for success)."""

    def __init__(self, codes: dict[str, str]) -> None:
        self.codes = codes
        self.deleted: list[str] = []

    def get_paginator(self, operation: str) -> Any:
        groups = [
            {
                "GroupId": group_id,
                "Tags": [
                    {"Key": names.TAG_LEASE, "Value": f"lease-{group_id}"},
                    {"Key": names.TAG_CREATED_AT, "Value": (NOW - timedelta(hours=1)).isoformat()},
                ],
            }
            for group_id in self.codes
        ]
        page: dict[str, Any] = {
            "describe_instances": {"Reservations": []},
            "describe_security_groups": {"SecurityGroups": groups},
        }[operation]

        class _Paginator:
            def paginate(self, **kwargs: Any) -> list[dict[str, Any]]:
                return [page]

        return _Paginator()

    def delete_security_group(self, GroupId: str) -> None:
        code = self.codes[GroupId]
        if code:
            raise ClientError({"Error": {"Code": code, "Message": code}}, "DeleteSecurityGroup")
        self.deleted.append(GroupId)


class _Ssm:
    def __init__(self) -> None:
        self.heartbeats: list[str] = []

    def put_parameter(self, **kwargs: Any) -> None:
        self.heartbeats.append(kwargs["Value"])


def test_expected_cleanup_outcomes_still_certify_the_pass() -> None:
    ec2 = _Ec2(
        {"sg-gone": "InvalidGroup.NotFound", "sg-attached": "DependencyViolation", "sg-ok": ""}
    )
    ssm = _Ssm()
    summary = janitor.run(ec2, ssm, FakeS3(), SETTINGS, NOW)  # type: ignore[arg-type]
    assert ec2.deleted == ["sg-ok"] and ssm.heartbeats == [NOW.isoformat()]
    assert summary["security_groups"]["blocked"] == ["sg-attached"]


def test_an_unexpected_failure_finishes_the_pass_but_writes_no_heartbeat() -> None:
    ec2 = _Ec2({"sg-denied": "UnauthorizedOperation", "sg-ok": ""})
    ssm = _Ssm()
    with pytest.raises(janitor.JanitorPassFailed, match="sg-denied"):
        janitor.run(ec2, ssm, FakeS3(), SETTINGS, NOW)  # type: ignore[arg-type]
    assert ec2.deleted == ["sg-ok"] and ssm.heartbeats == []


def test_a_record_deleted_after_the_listing_is_skipped_not_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s3 = FakeS3()
    s3.put_object(Bucket="records", Key="images/gone.json", Body=b"{}")
    real_get = s3.get_object

    def deleted_meanwhile(Bucket: str, Key: str, **kwargs: Any) -> Any:
        s3.objects.pop(Key, None)  # `destroy` removed it after the listing
        return real_get(Bucket, Key, **kwargs)

    s3.get_object = deleted_meanwhile  # type: ignore[method-assign]
    ssm = _Ssm()
    summary = janitor.run(_Ec2({}), ssm, s3, SETTINGS, NOW)  # type: ignore[arg-type]
    assert ssm.heartbeats == [NOW.isoformat()]
    (images,) = [scan for scan in summary["maintenance"] if scan["name"] == "images"]
    assert images["failures"] == [] and images["complete"]


# --- host-image cleanup, through the routine the janitor, bakes and destroy share --------------


def _bake_image(ec2: FakeImages, bake: str, installation: str = "installation-1") -> str:
    return ec2.add_image({names.TAG_INSTALLATION: installation, names.TAG_BAKE: bake})


def _write(s3: FakeS3, bake: str, **fields: Any) -> str:
    key = CLEANUP.key(bake)
    record = {"bake_id": bake, "image_ids": [], "snapshot_ids": [], **fields}
    s3.put_object(Bucket="records", Key=key, Body=json.dumps(record).encode())
    return key


def _read(s3: FakeS3, key: str) -> dict[str, Any]:
    return json.loads(s3.objects[key][0])


def _expired_draft(s3: FakeS3, bake: str) -> str:
    return _write(
        s3, bake, state=names.IMAGE_DRAFT, expires_at=(NOW - timedelta(hours=1)).isoformat()
    )


def _image_pass(ec2: FakeImages, s3: FakeS3, now: datetime) -> dict[str, Any]:
    scan = janitor.Scan("images")
    summary = janitor._image_cleanup(  # pyright: ignore[reportPrivateUsage]
        ec2,  # type: ignore[arg-type]
        s3,  # type: ignore[arg-type]
        SETTINGS,
        now,
        scan,
    )
    assert scan.failures == [] and scan.complete
    return summary


def test_reclaiming_settles_a_grace_period_after_reclamation_not_after_the_draft_was_written() -> (
    None
):
    """An expired draft was written long ago, but its image request may be recent; the record
    becomes reclaimed only after a quiet pass a grace period after the janitor claimed it."""
    ec2, s3 = FakeImages(), FakeS3()
    image = _bake_image(ec2, "old")
    key = _expired_draft(s3, "old")
    summary = _image_pass(ec2, s3, NOW)
    assert summary["claimed"] == [key]
    assert ec2.calls[-2:] == [f"deregister {image}", f"delete {image.replace('ami-', 'snap-')}"]
    record = _read(s3, key)
    assert record["state"] == names.IMAGE_RECLAIMING
    assert record["image_ids"] == [image], "saved before deleting"
    _image_pass(ec2, s3, NOW + timedelta(minutes=5))
    assert _read(s3, key)["state"] == names.IMAGE_RECLAIMING
    _image_pass(ec2, s3, NOW + CLEANUP.grace)
    assert _read(s3, key)["state"] == names.IMAGE_RECLAIMED, "kept, never deleted"


def test_an_image_listed_late_is_still_reclaimed() -> None:
    """EC2 doesn't list the image (or know its ID) until after the record settled: the janitor's
    revisits of reclaimed records catch it, and an empty listing never erased anything."""
    ec2, s3 = FakeImages(), FakeS3()
    late = _bake_image(ec2, "slow")
    ec2.unlisted |= {late, late.replace("ami-", "snap-")}
    key = _expired_draft(s3, "slow")
    _image_pass(ec2, s3, NOW)
    _image_pass(ec2, s3, NOW + CLEANUP.grace)
    assert _read(s3, key)["state"] == names.IMAGE_RECLAIMED and late in ec2.images
    ec2.unlisted.clear()
    _image_pass(ec2, s3, NOW + CLEANUP.grace + timedelta(minutes=5))
    assert ec2.images == {} and ec2.snapshots == {}
    assert _read(s3, key)["image_ids"] == [late]


def test_a_known_image_ec2_briefly_doesnt_know_is_deleted_once_it_does() -> None:
    ec2, s3 = FakeImages(), FakeS3()
    image = _bake_image(ec2, "b")
    ec2.unknown.add(image)
    ec2.unlisted.add(image)
    key = _write(
        s3,
        "b",
        state=names.IMAGE_RECLAIMING,
        reclaimed_from=names.IMAGE_DRAFT,
        reclaim_started_at=NOW.isoformat(),
        image_ids=[image],
    )
    _image_pass(ec2, s3, NOW)
    assert image in ec2.images and _read(s3, key)["image_ids"] == [image]
    ec2.unknown.clear()
    _image_pass(ec2, s3, NOW + timedelta(minutes=5))
    assert image not in ec2.images


def test_a_draft_published_since_it_was_listed_is_left_alone() -> None:
    """The bake publishes between the janitor's read and its claim: the claim's conditional
    write fails, and nothing is deleted."""
    ec2, s3 = FakeImages(), FakeS3()
    image = _bake_image(ec2, "late")
    key = _expired_draft(s3, "late")

    def bake_publishes_first(written: str, body: bytes) -> None:
        if json.loads(body)["state"] == names.IMAGE_RECLAIMING:
            s3.before_put = None
            _write(s3, "late", state=names.IMAGE_PUBLISHED, image_ids=[image])

    s3.before_put = bake_publishes_first
    summary = _image_pass(ec2, s3, NOW)
    assert image in ec2.images and _read(s3, key)["state"] == names.IMAGE_PUBLISHED
    assert summary["claimed"] == []


def test_passes_are_safe_to_repeat() -> None:
    ec2, s3 = FakeImages(), FakeS3()
    _bake_image(ec2, "again")
    key = _expired_draft(s3, "again")
    for minutes in (0, 0, 1, 1, 31, 31, 40):
        _image_pass(ec2, s3, NOW + timedelta(minutes=minutes))
    assert _read(s3, key)["state"] == names.IMAGE_RECLAIMED
    assert ec2.images == {} and ec2.snapshots == {}


def test_another_installations_images_are_never_selected() -> None:
    """A stack recreated under the same name is a new installation: its cleanup lists by its own
    installation ID, so a predecessor's image with the same bake tag is invisible to it."""
    ec2, s3 = FakeImages(), FakeS3()
    theirs = _bake_image(ec2, "shared-name", installation="installation-0")
    _expired_draft(s3, "shared-name")
    for minutes in (0, 31):
        _image_pass(ec2, s3, NOW + timedelta(minutes=minutes))
    assert theirs in ec2.images


class _Crash(BaseException):
    """The process dying: not an error anything handles."""


def _crash_on(s3: FakeS3, state: str) -> None:
    """Simulate a process dying right after its external side effects, before it records the
    record's next state: the write moving the record to `state` fails."""

    def crash(key: str, body: bytes) -> None:
        if json.loads(body)["state"] == state:
            s3.before_put = None
            raise _Crash("the process died here")

    s3.before_put = crash


def test_retention_interrupted_after_untagging_is_finished_by_the_janitor() -> None:
    """destroy --keep-host-images detaches the image and snapshot, then dies before recording
    it. The janitor, whose IAM no longer lets it touch them (they lost its installation's tag),
    finishes by checking the outcome instead of repeating the untagging."""
    ec2, s3 = FakeImages(acting_for="installation-1"), FakeS3()
    image = _bake_image(ec2, "kept")
    snapshot = image.replace("ami-", "snap-")
    key = _write(
        s3,
        "kept",
        state=names.IMAGE_RETAINING,
        retain_started_at=NOW.isoformat(),
        image_ids=[image],
        snapshot_ids=[snapshot],
    )
    _crash_on(s3, names.IMAGE_RETAINED)
    with pytest.raises(_Crash):
        janitor.cleanup_pass(ec2, s3, CLEANUP, key, NOW)  # type: ignore[arg-type]
    assert names.TAG_INSTALLATION not in ec2.tags(image)
    assert _read(s3, key)["state"] == names.IMAGE_RETAINING
    _image_pass(ec2, s3, NOW + timedelta(minutes=5))  # asserts no failures
    assert _read(s3, key)["state"] == names.IMAGE_RETAINED
    assert image in ec2.images and snapshot in ec2.snapshots
    assert ec2.denied == [], "finished by checking the outcome, not by being refused"


def test_reclamation_interrupted_after_deleting_is_settled_by_a_later_pass() -> None:
    ec2, s3 = FakeImages(acting_for="installation-1"), FakeS3()
    _bake_image(ec2, "gone")
    key = _expired_draft(s3, "gone")
    _image_pass(ec2, s3, NOW)
    assert ec2.images == {} and ec2.snapshots == {}
    _crash_on(s3, names.IMAGE_RECLAIMED)
    with pytest.raises(_Crash):
        janitor.cleanup_pass(ec2, s3, CLEANUP, key, NOW + CLEANUP.grace)  # type: ignore[arg-type]
    _image_pass(ec2, s3, NOW + CLEANUP.grace)
    assert _read(s3, key)["state"] == names.IMAGE_RECLAIMED


def _revisit_finding_a_late_image(ec2: FakeImages, s3: FakeS3) -> tuple[str, str, datetime]:
    """A draft reclaimed and settled while its image was still unlisted; the image then shows up.
    Returns the record key, the image, and when the record settled."""
    late = _bake_image(ec2, "late")
    ec2.unlisted |= {late, late.replace("ami-", "snap-")}
    key = _expired_draft(s3, "late")
    _image_pass(ec2, s3, NOW)
    settled = NOW + CLEANUP.grace
    _image_pass(ec2, s3, settled)
    assert _read(s3, key)["state"] == names.IMAGE_RECLAIMED
    ec2.unlisted.clear()
    return key, late, settled


def test_work_found_by_a_revisit_is_retried_past_the_revisit_window() -> None:
    """A late image is found just before the window closes, but can't be deleted yet: the record
    goes back to reclaiming, and the janitor keeps at it after the window."""
    ec2, s3 = FakeImages(), FakeS3()
    key, late, settled = _revisit_finding_a_late_image(ec2, s3)
    ec2.images[late]["State"] = "pending"  # found, but not deletable yet
    _image_pass(ec2, s3, settled + CLEANUP.revisit - timedelta(minutes=1))
    assert _read(s3, key)["state"] == names.IMAGE_RECLAIMING and late in ec2.images
    ec2.images[late]["State"] = "available"
    _image_pass(ec2, s3, settled + 2 * CLEANUP.revisit)
    assert ec2.images == {} and ec2.snapshots == {}
    _image_pass(ec2, s3, settled + 2 * CLEANUP.revisit + timedelta(minutes=5))
    assert _read(s3, key)["state"] == names.IMAGE_RECLAIMED


def test_a_revisit_interrupted_right_after_discovery_resumes_past_the_window() -> None:
    """The pass that finds the late image dies before attempting anything; the next pass comes
    after the window. The discovery was recorded as reopened work, so the image still goes."""
    ec2, s3 = FakeImages(), FakeS3()
    key, late, settled = _revisit_finding_a_late_image(ec2, s3)

    def die(**kwargs: Any) -> Any:
        raise _Crash("the process died here")

    ec2.deregister_image = die  # type: ignore[method-assign]
    revisit = settled + CLEANUP.revisit - timedelta(minutes=1)
    clients: tuple[Any, Any] = (ec2, s3)
    with pytest.raises(_Crash):
        janitor.cleanup_pass(*clients, CLEANUP, key, revisit)
    record = _read(s3, key)
    assert record["state"] == names.IMAGE_RECLAIMING and late in record["image_ids"]
    del ec2.deregister_image  # back to the class's
    _image_pass(ec2, s3, settled + 2 * CLEANUP.revisit)
    assert ec2.images == {} and ec2.snapshots == {}


# --- the conditional-write core -------------------------------------------------------------------


class _Store:
    bucket = "records"


STORE = _Store()


def _error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "PutObject")


@pytest.mark.parametrize("how", ["lost reply", "own retry refused", "transient then landed"])
def test_a_create_whose_outcome_is_unclear_is_resolved_by_reading_back(how: str) -> None:
    s3: Any = FakeS3()
    if how == "lost reply":
        s3.lose_put_reply = True
    elif how == "own retry refused":
        s3.refuse_own_retry = True
    else:
        s3.put_errors = [_error("SlowDown")]
    assert janitor.create_record(s3, STORE, "k", {"id": "mine"})
    assert _read(s3, "k") == {"id": "mine"}


def test_a_create_refused_by_someone_elses_record_is_not_ours() -> None:
    s3: Any = FakeS3()
    assert janitor.create_record(s3, STORE, "k", {"id": "theirs"})
    assert not janitor.create_record(s3, STORE, "k", {"id": "mine"})


def test_a_plain_failure_is_raised_not_retried() -> None:
    s3: Any = FakeS3()
    s3.put_errors = [_error("AccessDenied")]
    with pytest.raises(ClientError):
        janitor.create_record(s3, STORE, "k", {"id": "mine"})
    janitor.create_record(s3, STORE, "k", {"x": 0})
    s3.put_errors = [RuntimeError("a bug")]
    with pytest.raises(RuntimeError):
        janitor.update_record(s3, STORE, "k", lambda d: {"x": 1})


def _add(item: str) -> janitor.Transform:
    def add(data: Any) -> Any:
        items = list(data.get("items", []))
        return data if item in items else {**data, "items": [*items, item]}

    return add


@pytest.mark.parametrize("how", ["lost reply", "own retry refused"])
def test_an_update_that_landed_without_a_reply_is_applied_once(how: str) -> None:
    s3: Any = FakeS3()
    janitor.create_record(s3, STORE, "k", {"items": []})
    if how == "lost reply":
        s3.lose_put_reply = True
    else:
        s3.refuse_own_retry = True
    assert janitor.update_record(s3, STORE, "k", _add("a")) == {"items": ["a"]}
    assert _read(s3, "k") == {"items": ["a"]}


def test_an_update_overtaken_by_another_writer_reapplies_on_their_version() -> None:
    s3: Any = FakeS3()
    janitor.create_record(s3, STORE, "k", {"items": []})
    overtaken = False

    def competitor(key: str, body: bytes) -> None:
        nonlocal overtaken
        if not overtaken:
            overtaken = True
            s3.before_put = None
            janitor.update_record(s3, STORE, "k", _add("theirs"))

    s3.before_put = competitor
    assert janitor.update_record(s3, STORE, "k", _add("mine")) == {"items": ["theirs", "mine"]}


def test_an_update_refused_by_its_transform_writes_nothing() -> None:
    s3: Any = FakeS3()
    janitor.create_record(s3, STORE, "k", {"state": "failed"})
    assert janitor.update_record(s3, STORE, "k", lambda d: None) is None
    assert janitor.update_record(s3, STORE, "missing", _add("a")) is None


def test_an_update_that_keeps_losing_reports_contention() -> None:
    s3: Any = FakeS3()
    janitor.create_record(s3, STORE, "k", {"items": []})
    s3.put_errors = [_error("PreconditionFailed")] * 10
    with pytest.raises(janitor.RecordContention):
        janitor.update_record(s3, STORE, "k", _add("a"), attempts=3)


def test_replace_and_delete_act_only_on_the_version_read() -> None:
    s3: Any = FakeS3()
    janitor.create_record(s3, STORE, "k", {"v": 1})
    old = s3.objects["k"][1]
    s3.lose_put_reply = True
    assert janitor.replace_record(s3, STORE, "k", old, {"v": 2}), "its own landed write"
    assert not janitor.replace_record(s3, STORE, "k", old, {"v": 3}), "a stale version"
    assert not janitor.delete_record(s3, STORE, "k", old)
    assert janitor.delete_record(s3, STORE, "k", s3.objects["k"][1])
    assert janitor.delete_record(s3, STORE, "k", old), "already gone counts as done"
