"""Pins and the janitor's side of them: creation, acquisition, the completion deadline, release,
loading the exact pinned environment, reference cleanup, pin deletion and the report-only
reclamation report, each with lost replies and competing transitions."""

import dataclasses
import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

from behaviors.rollouts.agents.containers import (
    ContainerError,
    PreparedEnvironment,
    ProviderPolicy,
    StoredImage,
)
from behaviors.rollouts.agents.containers.policy import admit
from behaviors.rollouts.agents.ec2 import deploy, janitor, names
from behaviors.rollouts.agents.ec2.artifacts import Records, artifact_key
from behaviors.rollouts.agents.ec2.pins import SKEW, Pins, pin_key
from behaviors.rollouts.agents.hosts.retention import PinError, PinState, pin_is_live

from .env_specs import compose_spec
from .fake_s3 import FakeS3

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
HOST = "111122223333.dkr.ecr.us-west-2.amazonaws.com"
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


class _Clock:
    def __init__(self, at: datetime = NOW) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def _digest(artifact_id: str) -> str:
    return "sha256:" + hashlib.sha256(artifact_id.encode()).hexdigest()


def _artifact(s3: FakeS3, artifact_id: str, **fields: Any) -> None:
    record = {
        "artifact_id": artifact_id,
        "origin": "build",
        "repository": f"behaviors/artifacts/{artifact_id}",
        "state": "published",
        "published_at": (NOW - timedelta(days=1)).isoformat(),
        "last_acquired_at": (NOW - timedelta(days=1)).isoformat(),
        "references": [],
        "images": {"r": {"digest": _digest(artifact_id), "owner_tag": f"a-{artifact_id}-0"}},
        **fields,
    }
    s3_any: Any = s3
    janitor.create_record(s3_any, SETTINGS.images, artifact_key(artifact_id), record)


def _read(s3: FakeS3, key: str) -> dict[str, Any]:
    return json.loads(s3.objects[key][0])


SPEC = compose_spec(
    "services:\n"
    "  agent:\n    image: alpine@sha256:" + "ab" * 32 + "\n    network_mode: none\n"
    "  db:\n    image: alpine@sha256:" + "ab" * 32 + "\n    network_mode: none\n"
)


def _stored(artifact_id: str, reference: str) -> StoredImage:
    store, _, digest = reference.partition("@")
    return StoredImage(store, artifact_id, digest, _digest(f"config of {reference}"))


def _reference(artifact_id: str, digest: str | None = None) -> str:
    return f"{HOST}/behaviors/artifacts/{artifact_id}@{digest or _digest(artifact_id)}"


def _prepared(
    artifacts: dict[str, str] | None = None, *, images: dict[str, str] | None = None
) -> PreparedEnvironment:
    """Services `agent` and `db`, each run from the image its artifact holds (or `images`)."""
    by_service = artifacts if artifacts is not None else {"agent": "a1", "db": "a2"}
    references = {name: _reference(by_service.get(name, name)) for name in ("agent", "db")}
    references.update(images or {})
    return PreparedEnvironment(
        spec=SPEC,
        admitted=admit(SPEC, ProviderPolicy()),
        platform="linux/amd64",
        images=references,
        stored={
            name: _stored(artifact_id, references[name]) for name, artifact_id in by_service.items()
        },
    )


def _pins(s3: FakeS3, clock: _Clock | None = None) -> Pins:
    s3_any: Any = s3
    return Pins(Records(s3_any, "records"), now=clock or _Clock())


def _world() -> FakeS3:
    s3 = FakeS3()
    _artifact(s3, "a1")
    _artifact(s3, "a2")
    return s3


def _assert_active_pins_protect_what_they_run(s3: FakeS3, now: datetime = NOW) -> None:
    """Every image in an active pin's manifest belongs to an artifact the pin references, which
    is published and holds that image (repository and digest) in its record."""
    for key in [k for k in s3.objects if k.startswith("pins/") and k.endswith("record.json")]:
        pin = _read(s3, key)
        if not janitor.pin_is_live(pin, now, SETTINGS) or pin["state"] != "active":
            continue
        manifest = _read(s3, key.replace("record.json", "manifest.json"))
        assert set(manifest["stored"]) == set(manifest["images"]), "every service stored"
        for service, stored in manifest["stored"].items():
            assert f"{stored['store']}@{stored['manifest_digest']}" == manifest["images"][service]
            assert stored["artifact_id"] in pin["artifacts"]
            record = _read(s3, artifact_key(stored["artifact_id"]))
            assert record["state"] == "published"
            assert pin["pin_id"] in record["references"]
            repository = stored["store"].partition("/")[2]
            digest = stored["manifest_digest"]
            assert record["repository"] == repository
            assert digest in {image["digest"] for image in record["images"].values()}


# --- pinning --------------------------------------------------------------------------------------


async def test_a_pin_references_every_artifact_and_restores_the_exact_environment() -> None:
    s3 = _world()
    pins = _pins(s3)
    prepared = _prepared()
    pin = await pins.pin(prepared, purpose="sweep", expires_at=NOW + timedelta(days=8))
    assert pin.state == "active" and pin.artifacts == ("a1", "a2")
    for artifact_id in ("a1", "a2"):
        assert _read(s3, artifact_key(artifact_id))["references"] == [pin.pin_id]
    loaded = await pins.load(pin.pin_id)
    assert loaded == prepared, "images, artifacts, grants and settings exactly as pinned"
    assert dict(loaded.spec.files) == dict(prepared.spec.files)


async def test_loading_doesnt_reprepare_even_if_policy_defaults_change() -> None:
    s3 = _world()
    pins = _pins(s3)
    prepared = _prepared()
    pin = await pins.pin(prepared, purpose="saved", expires_at=None)
    loaded = await pins.load(pin.pin_id)
    assert loaded.admitted == prepared.admitted
    assert loaded.admitted != admit(SPEC, ProviderPolicy(default_cpus=1.0))


async def test_an_environment_without_stored_artifacts_cant_be_pinned() -> None:
    with pytest.raises(PinError, match="stored artifacts"):
        await _pins(_world()).pin(_prepared({}), purpose="sweep", expires_at=None)


async def test_an_artifact_no_longer_published_fails_the_pin_and_leaves_nothing_live() -> None:
    s3 = FakeS3()
    _artifact(s3, "a1")
    _artifact(s3, "a2", state="reclaiming")
    pins = _pins(s3)
    with pytest.raises(PinError, match="a2 can't be pinned.*reclaiming, not published"):
        await pins.pin(_prepared(), purpose="sweep", expires_at=None)
    (pin,) = await pins.list()
    assert pin.state == "abandoned"
    # a1 still names it until the janitor cleans references; it no longer keeps a1.
    s3_any: Any = s3
    liveness = janitor._PinLiveness(s3_any, SETTINGS, NOW)  # pyright: ignore[reportPrivateUsage]
    assert not liveness.live(pin.pin_id)


@pytest.mark.parametrize("how", ["lose_put_reply", "refuse_own_retry"])
async def test_writes_whose_replies_are_lost_are_applied_once(how: str) -> None:
    s3 = _world()
    puts = 0

    def unclear_third_put(key: str, body: bytes) -> None:
        nonlocal puts
        puts += 1
        if puts in (1, 4, 5):  # the pin's record, an acquisition, the completion
            setattr(s3, how, True)

    s3.before_put = unclear_third_put
    pin = await _pins(s3).pin(_prepared(), purpose="sweep", expires_at=None)
    assert pin.state == "active"
    assert _read(s3, artifact_key("a1"))["references"] == [pin.pin_id]
    _assert_active_pins_protect_what_they_run(s3)


async def test_a_driver_paused_past_its_deadline_fails_instead_of_completing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s3 = _world()
    clock = _Clock()
    pins = _pins(s3, clock)
    real_update = Records.update

    async def pause_before_completing(self: Records, key: str, transform: Any) -> Any:
        if key.endswith("record.json"):
            clock.at = NOW + timedelta(minutes=10) - SKEW  # at the deadline less the margin
        return await real_update(self, key, transform)

    monkeypatch.setattr(Records, "update", pause_before_completing)
    with pytest.raises(PinError, match="missed its deadline"):
        await pins.pin(_prepared(), purpose="sweep", expires_at=None)
    (pin,) = await pins.list()
    assert pin.state == "abandoned"


async def test_completion_loses_to_an_abandonment_that_got_there_first() -> None:
    s3 = _world()
    pins = _pins(s3)

    def janitor_first(key: str, body: bytes) -> None:
        if key.endswith("record.json") and json.loads(body).get("state") == "active":
            s3.before_put = None
            record = _read(s3, key)
            janitor.replace_record(
                s3,  # pyright: ignore[reportArgumentType]
                SETTINGS.images,
                key,
                s3.objects[key][1],
                {**record, "state": "abandoned"},
            )

    s3.before_put = janitor_first
    with pytest.raises(PinError, match="missed its deadline"):
        await pins.pin(_prepared(), purpose="sweep", expires_at=None)


async def test_a_pin_its_caller_never_received_is_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The completion landed, but the call failed afterwards: nothing may stay pinned."""
    s3 = _world()
    pins = _pins(s3)
    real_update = Records.update
    failed = False

    async def lose_after_completing(self: Records, key: str, transform: Any) -> Any:
        nonlocal failed
        result = await real_update(self, key, transform)
        if (
            not failed
            and key.endswith("record.json")
            and result is not None
            and result["state"] == "active"
        ):
            failed = True
            raise RuntimeError("the connection dropped after the write")
        return result

    monkeypatch.setattr(Records, "update", lose_after_completing)
    with pytest.raises(RuntimeError):
        await pins.pin(_prepared(), purpose="sweep", expires_at=None)
    (pin,) = await pins.list()
    assert pin.state == "released"


async def test_release_and_expiry() -> None:
    s3 = _world()
    clock = _Clock()
    pins = _pins(s3, clock)
    pin = await pins.pin(_prepared(), purpose="sweep", expires_at=NOW + timedelta(days=1))
    assert await pins.release(pin.pin_id)
    assert await pins.release(pin.pin_id), "idempotent"
    with pytest.raises(PinError, match="released"):
        await pins.load(pin.pin_id)
    other = await pins.pin(_prepared(), purpose="sweep", expires_at=NOW + timedelta(days=1))
    clock.at = NOW + timedelta(days=2)
    expired = await pins.get(other.pin_id)
    assert expired is not None and expired.state is PinState.ACTIVE
    assert not pin_is_live(expired, clock.at)
    assert not await pins.release("no-such-pin")


# --- the janitor ----------------------------------------------------------------------------------


def _pin_record(s3: FakeS3, pin_id: str, **fields: Any) -> None:
    record = {
        "pin_id": pin_id,
        "state": "active",
        "artifacts": [],
        "pending_until": (NOW + timedelta(minutes=10)).isoformat(),
        "expires_at": None,
        **fields,
    }
    janitor.create_record(s3, SETTINGS.images, pin_key(pin_id), record)  # pyright: ignore[reportArgumentType]


def _janitor_pass(s3: FakeS3, now: datetime = NOW) -> tuple[dict[str, Any], list[str]]:
    s3_any: Any = s3
    liveness = janitor._PinLiveness(s3_any, SETTINGS, now)  # pyright: ignore[reportPrivateUsage]
    pin_scan, reference_scan = janitor.Scan("pins"), janitor.Scan("references")
    pins = janitor.pins_pass(s3_any, SETTINGS, now, liveness, pin_scan)
    cleaned = janitor.clean_references(s3_any, SETTINGS, liveness, reference_scan)
    assert pin_scan.failures == [] and reference_scan.failures == []
    assert pin_scan.complete and reference_scan.complete
    return pins, cleaned


def test_the_janitor_abandons_a_pending_pin_only_after_its_deadline_and_the_margin() -> None:
    s3 = FakeS3()
    _pin_record(s3, "p", state="pending")
    _janitor_pass(s3, NOW + timedelta(minutes=10))
    assert _read(s3, pin_key("p"))["state"] == "pending", "the driver may still be completing"
    pins, _ = _janitor_pass(s3, NOW + timedelta(minutes=10) + SKEW)
    assert pins["abandoned"] == ["p"] and _read(s3, pin_key("p"))["state"] == "abandoned"


def test_references_of_pins_that_keep_nothing_are_removed_and_live_ones_kept() -> None:
    s3 = FakeS3()
    _pin_record(s3, "active")
    _pin_record(s3, "pending", state="pending")
    _pin_record(s3, "released", state="released", ended_at=NOW.isoformat())
    _pin_record(s3, "abandoned", state="abandoned", ended_at=NOW.isoformat())
    _pin_record(s3, "expired", expires_at=(NOW - timedelta(hours=1)).isoformat())
    refs = ["active", "pending", "released", "abandoned", "expired", "deleted"]
    _artifact(s3, "a1", references=refs)
    _, cleaned = _janitor_pass(s3)
    assert cleaned == [artifact_key("a1")]
    assert _read(s3, artifact_key("a1"))["references"] == ["active", "pending"]


def test_a_pin_created_after_the_janitor_listed_pins_is_not_mistaken_for_dead() -> None:
    s3 = FakeS3()
    _artifact(s3, "a1")
    s3_any: Any = s3
    liveness = janitor._PinLiveness(s3_any, SETTINGS, NOW)  # pyright: ignore[reportPrivateUsage]
    janitor.pins_pass(s3_any, SETTINGS, NOW, liveness, janitor.Scan("pins"))
    _pin_record(s3, "new", state="pending")  # a driver pins meanwhile...
    record = _read(s3, artifact_key("a1"))
    janitor.replace_record(
        s3_any,
        SETTINGS.images,
        artifact_key("a1"),
        s3.objects[artifact_key("a1")][1],
        {**record, "references": ["new"]},
    )  # ...and acquires
    janitor.clean_references(s3_any, SETTINGS, liveness, janitor.Scan("references"))
    assert _read(s3, artifact_key("a1"))["references"] == ["new"]


def test_cleaning_keeps_a_reference_added_while_it_works() -> None:
    s3 = FakeS3()
    _pin_record(s3, "dead", state="released", ended_at=NOW.isoformat())
    _pin_record(s3, "racer", state="pending")
    _artifact(s3, "a1", references=["dead"])

    def acquire_meanwhile(key: str, body: bytes) -> None:
        s3.before_put = None
        record = _read(s3, key)
        janitor.replace_record(
            s3,  # pyright: ignore[reportArgumentType]
            SETTINGS.images,
            key,
            s3.objects[key][1],
            {**record, "references": [*record["references"], "racer"]},
        )

    s3.before_put = acquire_meanwhile
    _janitor_pass(s3)
    assert _read(s3, artifact_key("a1"))["references"] == ["racer"]


def test_ended_pins_are_deleted_after_the_grace_period_files_first() -> None:
    s3 = FakeS3()
    _pin_record(s3, "old", state="released", ended_at=(NOW - timedelta(days=8)).isoformat())
    _pin_record(s3, "recent", state="released", ended_at=(NOW - timedelta(days=1)).isoformat())
    for pin_id in ("old", "recent"):
        s3.put_object(Bucket="records", Key=f"pins/{pin_id}/spec.tar", Body=b"tar")
    s3.put_object(Bucket="records", Key="pins/orphan/spec.tar", Body=b"tar")
    body, etag, _ = s3.objects["pins/orphan/spec.tar"]
    s3.objects["pins/orphan/spec.tar"] = (body, etag, NOW - timedelta(days=8))
    pins, _ = _janitor_pass(s3)
    assert sorted(pins["deleted"]) == ["old", "orphan"]
    assert sorted(s3.objects) == ["pins/recent/record.json", "pins/recent/spec.tar"]


# --- the report -----------------------------------------------------------------------------------


class _Ecr:
    def describe_images(self, **kwargs: Any) -> dict[str, Any]:
        return {"imageDetails": [{"imageSizeInBytes": 100} for _ in kwargs["imageIds"]]}


DONE = [{"name": "pins", "complete": True, "failures": [], "last_key": ""}]


def _report(s3: FakeS3, time_left: float = 1000.0) -> dict[str, Any]:
    """The report, with budgeted clients in a report phase that has `time_left`."""
    budget = janitor.Budget()
    s3_any: Any = janitor.Budgeted(s3, budget)
    ecr: Any = janitor.Budgeted(_Ecr(), budget)
    deadline = janitor.Deadline(lambda: time_left, reserve_s=janitor.REPORT_RESERVE_S)
    with budget.phase(deadline):
        return janitor.reclamation_report(s3_any, ecr, SETTINGS, NOW, maintenance=DONE)


def test_the_report_names_exactly_what_reclamation_would_take() -> None:
    s3 = FakeS3()
    old = (NOW - timedelta(days=8)).isoformat()
    _pin_record(s3, "live")
    _pin_record(s3, "gone", state="released", ended_at=old)
    _artifact(s3, "unused", last_acquired_at=old)
    _artifact(s3, "recent")
    _artifact(s3, "pinned", last_acquired_at=old, references=["live"])
    _artifact(s3, "unpinned", last_acquired_at=old, references=["gone"])
    _artifact(s3, "legacy", published_at=old, last_acquired_at=None)
    _artifact(s3, "no_dates", published_at=None, last_acquired_at=None)
    _artifact(s3, "broken", state="failed")
    report = _report(s3)
    assert report["complete"] and report["inventory_complete"] and report["mode"] == "report"
    assert sorted(e["artifact_id"] for e in report["eligible"]) == ["legacy", "unpinned", "unused"]
    assert [e["artifact_id"] for e in report["failed"]] == ["broken"]
    assert report["estimated_image_bytes"]["eligible"] == 300
    assert "estimates" in report["note"]
    assert json.loads(s3.objects[names.RECLAMATION_REPORT_KEY][0]) == report
    assert _read(s3, artifact_key("unused"))["state"] == "published", "report only"


def test_a_report_out_of_time_says_it_is_incomplete() -> None:
    s3 = FakeS3()
    _artifact(s3, "a1")
    report = _report(s3, time_left=1.0)
    assert not report["complete"] and not report["inventory_complete"]
    assert report["incomplete_because"] == ["the report's scan didn't finish"]


# --- the invariant --------------------------------------------------------------------------------


def _assert_report_is_safe(s3: FakeS3, report: dict[str, Any], now: datetime) -> None:
    """Nothing a live pin covers, and nothing used within the TTL, is ever reported eligible;
    every reference names a pin that exists or ended."""
    eligible = {e["artifact_id"] for e in report["eligible"]}
    pins = {
        key: json.loads(body)
        for key, (body, _, _) in s3.objects.items()
        if key.startswith("pins/") and key.endswith("record.json")
    }
    for pin in pins.values():
        if janitor.pin_is_live(pin, now, SETTINGS):
            assert not eligible & set(pin["artifacts"]), f"live pin {pin['pin_id']} lost"
    for artifact_id in eligible:
        record = _read(s3, artifact_key(artifact_id))
        last = record.get("last_acquired_at") or record["published_at"]
        assert now - datetime.fromisoformat(last) >= SETTINGS.cache_ttl


async def test_through_a_sequence_of_pins_failures_and_passes_nothing_live_is_ever_eligible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s3 = FakeS3()
    stale = (NOW - timedelta(days=30)).isoformat()
    for artifact_id in ("a1", "a2", "a3"):
        _artifact(s3, artifact_id, last_acquired_at=stale, published_at=stale)
    clock = _Clock()
    pins = _pins(s3, clock)
    sweep = await pins.pin(_prepared(), purpose="sweep", expires_at=NOW + timedelta(days=3))
    saved = await pins.pin(_prepared({"agent": "a3", "db": "a3"}), purpose="saved", expires_at=None)
    s3.lose_put_reply = True  # an unclear write in the middle of another pin
    failing = _prepared({"agent": "a1", "db": "missing"})
    with pytest.raises(PinError):
        await pins.pin(failing, purpose="sweep", expires_at=None)
    s3_any: Any = s3
    for day in range(0, 20, 2):
        clock.at = now = NOW + timedelta(days=day)
        if day == 4:
            await pins.release(sweep.pin_id)  # after its expiry: changes nothing that matters
        _janitor_pass(s3, now)
        report = janitor.reclamation_report(s3_any, _Ecr(), SETTINGS, now, maintenance=DONE)
        _assert_report_is_safe(s3, report, now)
        _assert_active_pins_protect_what_they_run(s3, now)
        eligible = {e["artifact_id"] for e in report["eligible"]}
        assert "a3" not in eligible, "the saved pin never expires"
        if day >= 12:
            # The sweep pin ended at day 3; acquisitions refreshed a1/a2 at day 0.
            assert {"a1", "a2"} <= eligible
    assert (await pins.get(saved.pin_id)).state == "active"  # type: ignore[union-attr]


# --- provenance -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("db_image", "why"),
    [
        (_reference("a2", "sha256:" + "9" * 64), "doesn't hold"),  # another digest
        (_reference("a1"), "doesn't hold"),  # a1's image, claimed to be in a2
    ],
    ids=["digest", "repository"],
)
async def test_a_pin_refuses_an_artifact_that_doesnt_hold_the_image_the_service_runs(
    db_image: str, why: str
) -> None:
    s3 = _world()
    pins = _pins(s3)
    mismatched = _prepared(images={"db": db_image})
    with pytest.raises(PinError, match=f"a2 can't be pinned.*{why}"):
        await pins.pin(mismatched, purpose="sweep", expires_at=None)
    (pin,) = await pins.list()
    assert pin.state == "abandoned"
    _assert_active_pins_protect_what_they_run(s3)


def test_a_prepared_environment_rejects_provenance_for_another_image() -> None:
    with pytest.raises(ContainerError, match="must run its stored copy"):
        PreparedEnvironment(
            spec=SPEC,
            admitted=admit(SPEC, ProviderPolicy()),
            platform="linux/amd64",
            images={"agent": _reference("a1"), "db": _reference("a2")},
            stored={
                "agent": _stored("a1", _reference("a2")),
                "db": _stored("a2", _reference("a2")),
            },
        )


# --- the janitor's phases -------------------------------------------------------------------------


class _NoHosts:
    """EC2 with nothing to clean up."""

    def get_paginator(self, operation: str) -> Any:
        page = {"describe_instances": {"Reservations": []}}.get(operation, {"SecurityGroups": []})

        class _Paginator:
            def paginate(self, **kwargs: Any) -> list[dict[str, Any]]:
                return [page]

        return _Paginator()


class _Heartbeats:
    def __init__(self) -> None:
        self.values: list[str] = []

    def put_parameter(self, **kwargs: Any) -> None:
        self.values.append(kwargs["Value"])


class _RepoEcr(_Ecr):
    """Also lists a repository's images, as for an artifact whose writer failed partway."""

    def __init__(self, repositories: dict[str, list[int]]) -> None:
        self.repositories = repositories

    def get_paginator(self, operation: str) -> Any:
        assert operation == "describe_images"
        ecr = self

        class _Paginator:
            def paginate(self, repositoryName: str) -> list[dict[str, Any]]:
                if repositoryName not in ecr.repositories:
                    raise ClientError(
                        {"Error": {"Code": "RepositoryNotFoundException"}}, "DescribeImages"
                    )
                sizes = ecr.repositories[repositoryName]
                return [{"imageDetails": [{"imageSizeInBytes": s}]} for s in sizes]  # one per page

        return _Paginator()


def _leases_blocked(heartbeat: str | None) -> list[str]:
    state = deploy.StackState(
        "UPDATE_COMPLETE",
        {names.PARAM_MAINTENANCE: "false"},
        {names.OUTPUT_TEMPLATE_VERSION: ".".join(map(str, names.TEMPLATE_VERSION))},
    )
    return deploy.lease_blockers("behaviors-ec2", state, heartbeat, NOW, needs_registry=False)


def _run(s3: FakeS3, *, time_left: Any = lambda: 120.0, ecr: Any = None) -> tuple[_Heartbeats, Any]:
    heartbeats = _Heartbeats()
    s3_any: Any = s3
    ec2: Any = _NoHosts()
    try:
        ssm: Any = heartbeats
        summary = janitor.run(
            ec2, ssm, s3_any, SETTINGS, NOW, ecr=ecr or _Ecr(), time_left=time_left
        )
    except janitor.JanitorPassFailed as exc:
        summary = exc
    return heartbeats, summary


def test_a_corrupt_pin_record_fails_maintenance_but_never_the_heartbeat() -> None:
    s3 = FakeS3()
    old = (NOW - timedelta(days=30)).isoformat()
    s3.put_object(Bucket="records", Key=pin_key("broken"), Body=b"{not json")
    _artifact(s3, "a1", last_acquired_at=old, references=["broken"])
    heartbeats, outcome = _run(s3)
    assert isinstance(outcome, janitor.JanitorPassFailed), "the invocation still alarms"
    assert "maintenance" in str(outcome) and "broken" in str(outcome)
    assert heartbeats.values == [NOW.isoformat()]
    assert _leases_blocked(heartbeats.values[-1]) == [], "leases go on"
    report = json.loads(s3.objects[names.RECLAMATION_REPORT_KEY][0])
    assert not report["inventory_complete"]
    assert "maintenance scan pins failed" in report["incomplete_because"]
    assert [u["key"] for u in report["uncertain"]] == [artifact_key("a1")]
    assert report["eligible"] == [], "an artifact whose pin can't be read is never eligible"


def test_an_s3_failure_during_maintenance_leaves_the_heartbeat_alone() -> None:
    s3 = FakeS3()
    _artifact(s3, "a1")
    real_get = s3.get_object

    def flaky(Bucket: str, Key: str, **kwargs: Any) -> Any:
        if Key.startswith("artifacts/"):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        return real_get(Bucket, Key, **kwargs)

    s3.get_object = flaky  # type: ignore[method-assign]
    heartbeats, outcome = _run(s3)
    assert isinstance(outcome, janitor.JanitorPassFailed)
    assert heartbeats.values == [NOW.isoformat()] and _leases_blocked(heartbeats.values[-1]) == []


def test_maintenance_out_of_time_is_incomplete_pauses_reclamation_and_keeps_leasing() -> None:
    """A store that outgrows one pass: maintenance stops partway, recorded as incomplete (not a
    failure); the report pauses reclamation; the heartbeat is unaffected."""
    s3 = FakeS3()
    _many_pins(s3, 20)
    spent = [0.0]

    def charge(operation: str, target: str) -> None:
        spent[0] += 1.0  # every S3 call takes a second

    s3.on_call = charge
    budget = janitor.MAINTENANCE_RESERVE_S + 25.0
    heartbeats, outcome = _run(s3, time_left=lambda: budget - spent[0])
    assert isinstance(outcome, dict)
    (pins_scan,) = [s for s in outcome["maintenance"] if s["name"] == "pins"]
    assert not pins_scan["complete"] and pins_scan["last_key"]
    assert 0 < len(outcome["pins"]["abandoned"]) < 20, "stopped partway"
    assert heartbeats.values == [NOW.isoformat()] and _leases_blocked(heartbeats.values[-1]) == []
    report = json.loads(s3.objects[names.RECLAMATION_REPORT_KEY][0])
    assert "maintenance scan pins didn't finish" in report["incomplete_because"]


def test_a_failed_artifact_is_measured_by_what_reached_its_repository_or_left_unknown() -> None:
    s3 = FakeS3()
    _artifact(s3, "partial", state="failed", images={})
    _artifact(s3, "nothing", state="failed", images={})
    heartbeats, outcome = _run(s3, ecr=_RepoEcr({"behaviors/artifacts/partial": [10, 20]}))
    report = json.loads(s3.objects[names.RECLAMATION_REPORT_KEY][0])
    sizes = {e["artifact_id"]: e["estimated_image_bytes"] for e in report["failed"]}
    assert sizes == {"partial": 30, "nothing": None}
    assert report["inventory_complete"]


# --- phase boundaries, end to end -----------------------------------------------------------------


def _verdict(s3: FakeS3, now: datetime = NOW) -> tuple[bool, str]:
    from behaviors.rollouts.agents.ec2.cli import describe_report

    complete, lines = describe_report(json.loads(s3.objects[names.RECLAMATION_REPORT_KEY][0]), now)
    return complete, "\n".join(lines)


def _many_pins(s3: FakeS3, count: int) -> None:
    for n in range(count):
        _pin_record(
            s3, f"p{n:03}", state="pending", pending_until=(NOW - timedelta(hours=1)).isoformat()
        )


@pytest.mark.parametrize("page", [0, 2], ids=["first-listing", "later-page"])
def test_a_listing_that_fails_pauses_reclamation_and_still_publishes_the_report(page: int) -> None:
    s3 = FakeS3()
    s3.page_size = 3
    _many_pins(s3, 10)
    s3.fail_listing[SETTINGS.pins_prefix] = page
    heartbeats, outcome = _run(s3)
    assert isinstance(outcome, janitor.JanitorPassFailed) and "pins" in str(outcome)
    assert heartbeats.values == [NOW.isoformat()] and _leases_blocked(heartbeats.values[-1]) == []
    report = json.loads(s3.objects[names.RECLAMATION_REPORT_KEY][0])
    (pins_scan,) = [s for s in report["maintenance"] if s["name"] == "pins"]
    assert pins_scan["failures"] and not pins_scan["complete"]
    assert not report["inventory_complete"]
    safe, text = _verdict(s3)
    assert not safe and "INCOMPLETE OR OUT OF DATE" in text and "maintenance pins: failed" in text
    abandoned = [k for k, (b, _, _) in s3.objects.items() if b"abandoned" in b]
    # Pins listed before the failure were handled, except the last: its files might have
    # continued on the page that failed, so it waits for the next pass.
    assert len(abandoned) == max(3 * page - 1, 0)


def test_time_spent_in_s3_calls_counts_and_the_pass_ends_within_its_budget() -> None:
    """Every S3 call costs time; a store too large for one pass is cut short with time left to
    write the report, rather than running into the invocation's timeout."""
    s3 = FakeS3()
    s3.page_size = 25
    _many_pins(s3, 200)
    budget = 120.0
    spent = [0.0]

    def charge(operation: str, target: str) -> None:
        spent[0] += 1.0

    s3.on_call = charge
    heartbeats, outcome = _run(s3, time_left=lambda: budget - spent[0])
    assert spent[0] <= budget, f"ran {spent[0] - budget:.0f}s past the invocation's timeout"
    assert isinstance(outcome, dict), "running out of time is incomplete, not a failure"
    (pins_scan,) = [s for s in outcome["maintenance"] if s["name"] == "pins"]
    assert not pins_scan["complete"] and pins_scan["last_key"].startswith("pins/p")
    assert heartbeats.values == [NOW.isoformat()]
    safe, text = _verdict(s3)
    assert not safe and "maintenance pins: incomplete" in text


def test_when_the_report_cant_be_written_the_old_one_reads_as_stale() -> None:
    s3 = FakeS3()
    old_report = {
        "generated_at": (NOW - timedelta(hours=2)).isoformat(),
        "mode": "report",
        "inventory_complete": True,
        "incomplete_because": [],
        "maintenance": [],
        "eligible": [],
        "uncertain": [],
        "failed": [],
    }
    s3.put_object(
        Bucket="records", Key=names.RECLAMATION_REPORT_KEY, Body=json.dumps(old_report).encode()
    )
    real_put = s3.put_object

    def no_report(Bucket: str, Key: str, Body: bytes, **kwargs: Any) -> Any:
        if Key == names.RECLAMATION_REPORT_KEY:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")
        return real_put(Bucket, Key, Body, **kwargs)

    s3.put_object = no_report  # type: ignore[method-assign]
    heartbeats, outcome = _run(s3)
    assert isinstance(outcome, janitor.JanitorPassFailed) and "report" in str(outcome)
    assert heartbeats.values == [NOW.isoformat()]
    safe, text = _verdict(s3)
    assert not safe and "STALE" in text, "an old complete report is never presented as current"


def test_the_cli_verdict() -> None:
    from behaviors.rollouts.agents.ec2.cli import describe_report

    fresh = {
        "generated_at": NOW.isoformat(),
        "mode": "report",
        "inventory_complete": True,
        "incomplete_because": [],
        "maintenance": [{"name": "pins", "complete": True, "failures": [], "last_key": ""}],
        "eligible": [],
        "uncertain": [],
        "failed": [],
    }
    assert describe_report(fresh, NOW)[0]
    assert not describe_report(
        {**fresh, "inventory_complete": False, "incomplete_because": ["x"]}, NOW
    )[0]
    older_janitor = {
        k: v for k, v in fresh.items() if k not in ("inventory_complete", "incomplete_because")
    }
    safe, lines = describe_report(older_janitor, NOW)
    assert not safe and any("older janitor" in line for line in lines)
    safe, lines = describe_report(fresh, NOW + timedelta(minutes=16))
    assert not safe and "STALE" in lines[1]


def test_no_scan_requests_a_page_once_its_time_is_used_up() -> None:
    """Just past the maintenance reserve, with every listing request taking 10 s: the first
    maintenance scan makes one request, no later maintenance scan makes any, and the report
    still lists and gets written."""
    s3 = FakeS3()
    s3.page_size = 1
    _many_pins(s3, 5)
    _artifact(s3, "a1")
    spent = [0.0]
    listed: list[str] = []

    def charge(operation: str, target: str) -> None:
        if operation == "ListObjectsV2":
            listed.append(target)
            spent[0] += 10.0

    s3.on_call = charge
    budget = janitor.MAINTENANCE_RESERVE_S + 1.0
    heartbeats, outcome = _run(s3, time_left=lambda: budget - spent[0])
    assert listed[:2] == [SETTINGS.images.prefix, SETTINGS.artifacts_prefix]
    assert listed.count(SETTINGS.pins_prefix) == 0, "later maintenance scans made no request"
    assert heartbeats.values == [NOW.isoformat()]
    report = json.loads(s3.objects[names.RECLAMATION_REPORT_KEY][0])
    assert not report["inventory_complete"]


class _SlowEcr(_RepoEcr):
    def __init__(self, repositories: dict[str, list[int]], charge: Any) -> None:
        super().__init__(repositories)
        self.charge = charge

    def get_paginator(self, operation: str) -> Any:
        inner = super().get_paginator(operation)
        charge = self.charge

        class _Paginator:
            def paginate(self, repositoryName: str) -> Iterator[dict[str, Any]]:
                for page in inner.paginate(repositoryName=repositoryName):
                    charge()
                    yield page

        return _Paginator()


def test_slow_size_estimates_give_way_to_the_report() -> None:
    s3 = FakeS3()
    repositories = {}
    for n in range(10):
        _artifact(s3, f"f{n}", state="failed", images={})
        repositories[f"behaviors/artifacts/f{n}"] = [1, 1, 1]  # three pages each
    spent = [0.0]

    def charge() -> None:
        spent[0] += 2.0

    heartbeats, outcome = _run(
        s3, time_left=lambda: 60.0 - spent[0], ecr=_SlowEcr(repositories, charge)
    )
    assert spent[0] <= 60.0
    report = json.loads(s3.objects[names.RECLAMATION_REPORT_KEY][0])
    sizes = [e["estimated_image_bytes"] for e in report["failed"]]
    assert len(sizes) == 10, "every failed artifact is still listed"
    assert 3 in sizes and None in sizes, "measured while time allowed, then unknown"


def test_the_cli_requires_an_explicit_safe_verdict() -> None:
    from behaviors.rollouts.agents.ec2.cli import describe_report

    contradictory = {
        "generated_at": NOW.isoformat(),
        "inventory_complete": False,
        "incomplete_because": [],
        "maintenance": [],
    }
    safe, lines = describe_report(contradictory, NOW)
    assert not safe and lines[0].endswith("INCOMPLETE OR OUT OF DATE")
    assert not describe_report({**contradictory, "inventory_complete": "yes"}, NOW)[0]


def test_one_repository_with_many_pages_is_cut_off_mid_listing() -> None:
    s3 = FakeS3()
    _artifact(s3, "huge", state="failed", images={})
    spent = [0.0]

    def charge() -> None:
        spent[0] += 2.0

    ecr = _SlowEcr({"behaviors/artifacts/huge": [1] * 100}, charge)  # 100 pages, 200 s
    heartbeats, outcome = _run(s3, time_left=lambda: 60.0 - spent[0], ecr=ecr)
    assert spent[0] <= 60.0, f"{spent[0]:.0f}s used of 60s"
    report = json.loads(s3.objects[names.RECLAMATION_REPORT_KEY][0])
    assert [e["estimated_image_bytes"] for e in report["failed"]] == [None]


def test_reading_many_pins_for_one_artifact_stops_at_the_deadline() -> None:
    """One artifact referencing 20 pins that are gone, and every pin read taking 10 s: the work
    inside that single record is bounded too, and the report still gets written in time."""
    s3 = FakeS3()
    orphans = [f"gone{n:02}" for n in range(20)]
    _artifact(s3, "a1", references=orphans, last_acquired_at=(NOW - timedelta(days=30)).isoformat())
    spent = [0.0]
    real_get = s3.get_object

    def slow_pin_reads(Bucket: str, Key: str, **kwargs: Any) -> Any:
        if Key.startswith(SETTINGS.pins_prefix):
            spent[0] += 10.0
        return real_get(Bucket, Key, **kwargs)

    s3.get_object = slow_pin_reads  # type: ignore[method-assign]
    heartbeats, outcome = _run(s3, time_left=lambda: 120.0 - spent[0])
    assert spent[0] <= 120.0, f"{spent[0]:.0f}s used of 120s"
    assert isinstance(outcome, dict), "running out of time is incomplete, not a failure"
    (references,) = [s for s in outcome["maintenance"] if s["name"] == "references"]
    assert not references["complete"]
    assert _read(s3, artifact_key("a1"))["references"] == orphans, "unjudged: left as it was"
    report = json.loads(s3.objects[names.RECLAMATION_REPORT_KEY][0])
    assert not report["inventory_complete"] and report["eligible"] == []
    assert heartbeats.values == [NOW.isoformat()]


# --- budgeted I/O: the general guarantee ----------------------------------------------------------


class _Calls:
    """Every S3 and ECR call of one pass, with the phase it ran in and the time left when it
    started; each costs `cost` seconds of a fake clock."""

    def __init__(
        self, s3: FakeS3, monkeypatch: pytest.MonkeyPatch, budget_s: float, cost: float
    ) -> None:
        self.spent = 0.0
        self.budget_s, self.cost = budget_s, cost
        self.phase = "maintenance"
        self.calls: list[tuple[str, str, str, float]] = []
        s3.on_call = self.charge
        real_report, real_write = janitor.reclamation_report, janitor.write_report

        def in_report(*args: Any, **kwargs: Any) -> Any:
            self.phase = "report"
            return real_report(*args, **kwargs)

        def in_write(*args: Any, **kwargs: Any) -> Any:
            self.phase = "write"
            return real_write(*args, **kwargs)

        monkeypatch.setattr(janitor, "reclamation_report", in_report)
        monkeypatch.setattr(janitor, "write_report", in_write)

    def time_left(self) -> float:
        return self.budget_s - self.spent

    def charge(self, operation: str, target: str) -> None:
        self.calls.append((self.phase, operation, target, self.time_left()))
        self.spent += self.cost

    def assert_each_call_started_in_time(self) -> None:
        reserve = {
            "maintenance": janitor.MAINTENANCE_RESERVE_S,
            "report": janitor.REPORT_RESERVE_S,
            "write": janitor.MAX_CALL_S,
        }
        late = [c for c in self.calls if c[3] < reserve[c[0]]]
        assert late == [], f"calls started after their phase's deadline: {late[:3]}"
        assert self.spent <= self.budget_s, f"{self.spent:.0f}s used of {self.budget_s:.0f}s"


def test_with_every_call_running_to_its_timeout_the_pass_still_ends_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worst case: every S3 call hangs until its timeout (`MAX_CALL_S`). No call starts
    after its phase's deadline, the report is written, and the pass fits the Lambda limit."""
    s3 = FakeS3()
    _many_pins(s3, 30)
    for n in range(10):
        _artifact(s3, f"a{n}", last_acquired_at=(NOW - timedelta(days=30)).isoformat())
    calls = _Calls(s3, monkeypatch, budget_s=120.0, cost=janitor.MAX_CALL_S)
    heartbeats, outcome = _run(s3, time_left=calls.time_left)
    calls.assert_each_call_started_in_time()
    assert heartbeats.values == [NOW.isoformat()]
    assert ("write", "PutObject", names.RECLAMATION_REPORT_KEY) in [c[:3] for c in calls.calls]
    report = json.loads(s3.objects[names.RECLAMATION_REPORT_KEY][0])
    assert not report["inventory_complete"]


def test_cached_pin_answers_dont_let_work_continue_past_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pins scan learns these pins are released (cached), so cleaning references needs no
    pin reads; its artifact reads and writes still stop at the deadline."""
    s3 = FakeS3()
    ended = (NOW - timedelta(days=1)).isoformat()
    pins = [f"r{n:02}" for n in range(5)]
    for pin_id in pins:
        _pin_record(s3, pin_id, state="released", ended_at=ended)
    for n in range(30):
        _artifact(s3, f"a{n:02}", references=pins)
    calls = _Calls(s3, monkeypatch, budget_s=janitor.MAINTENANCE_RESERVE_S + 40.0, cost=1.0)
    heartbeats, outcome = _run(s3, time_left=calls.time_left)
    calls.assert_each_call_started_in_time()
    assert isinstance(outcome, dict)
    (references,) = [s for s in outcome["maintenance"] if s["name"] == "references"]
    assert not references["complete"]
    untouched = [n for n in range(30) if _read(s3, artifact_key(f"a{n:02}"))["references"]]
    assert untouched, "the deadline stopped the cleaning partway"


def test_a_budgeted_client_refuses_calls_and_pages_after_the_deadline() -> None:
    s3 = FakeS3()
    _many_pins(s3, 3)
    s3.page_size = 1
    budget = janitor.Budget()
    client: Any = janitor.Budgeted(s3, budget)
    left = [10.0]
    with budget.phase(janitor.Deadline(lambda: left[0], reserve_s=5.0)):
        pages = client.get_paginator("list_objects_v2").paginate(Bucket="records", Prefix="pins/")
        assert next(iter(pages))["Contents"]
        left[0] = 4.0
        with pytest.raises(janitor.OutOfTime):
            next(iter(pages))
        with pytest.raises(janitor.OutOfTime):
            client.get_object(Bucket="records", Key=pin_key("p000"))
    assert client.get_object(Bucket="records", Key=pin_key("p000")), "unbounded outside a phase"


def test_running_out_after_the_listing_ended_still_leaves_the_scan_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pins scan handles its last pin once the listing is exhausted; if time runs out
    there, the scan must not count as complete."""
    s3 = FakeS3()
    _many_pins(s3, 1)
    left = [janitor.MAINTENANCE_RESERVE_S + 100.0]
    real_scan = janitor.scan_objects

    def time_runs_out_as_the_pins_listing_ends(*args: Any, **kwargs: Any) -> Any:
        yield from real_scan(*args, **kwargs)
        if args[2] == SETTINGS.pins_prefix:
            left[0] = 0.0

    monkeypatch.setattr(janitor, "scan_objects", time_runs_out_as_the_pins_listing_ends)
    heartbeats, outcome = _run(s3, time_left=lambda: left[0])
    assert isinstance(outcome, dict)
    (pins_scan,) = [s for s in outcome["maintenance"] if s["name"] == "pins"]
    assert not pins_scan["complete"]
    assert _read(s3, pin_key("p000"))["state"] == "pending", "not handled: left for later"


def test_each_pass_reports_incomplete_phases_as_embedded_metrics(
    capsys: pytest.CaptureFixture[str],
) -> None:
    s3 = FakeS3()
    s3.fail_listing[SETTINGS.pins_prefix] = 0
    _run(s3)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if "_aws" in line]
    (total,) = [line for line in lines if janitor.METRIC_INCOMPLETE_PHASES in line]
    assert total[janitor.METRIC_INCOMPLETE_PHASES] == 1 and total["Stack"] == SETTINGS.stack
    directive = total["_aws"]["CloudWatchMetrics"][0]
    assert directive["Namespace"] == SETTINGS.metrics_namespace
    assert directive["Dimensions"] == [["Stack"]]
    phases = {
        line["Phase"]: line[janitor.METRIC_PHASE_INCOMPLETE] for line in lines if "Phase" in line
    }
    assert phases == {"images": 0, "stale_writers": 0, "pins": 1, "references": 0}


def test_the_cli_presents_the_report_as_an_advisory_inventory() -> None:
    from behaviors.rollouts.agents.ec2.cli import describe_report

    report = {
        "generated_at": NOW.isoformat(),
        "inventory_complete": True,
        "incomplete_because": [],
        "maintenance": [],
    }
    complete, lines = describe_report(report, NOW)
    assert complete and lines[0] == "reclamation inventory: complete and current"
    assert any("advisory" in line and "per artifact" in line for line in lines)
    assert not any("safe" in line.lower() for line in lines), "it never authorizes deletion"


# --- deleting what reclamation allows -------------------------------------------------------------

RECLAIMING = dataclasses.replace(SETTINGS, reclaim_artifacts=True)
IDLE = (NOW - timedelta(days=8)).isoformat()


class _DeletingEcr(_Ecr):
    """Repositories that exist until deleted."""

    def __init__(self, *repositories: str) -> None:
        self.repositories = set(repositories)
        self.deleted: list[str] = []

    def delete_repository(self, repositoryName: str, force: bool) -> None:
        assert force, "a repository is deleted with its images"
        if repositoryName not in self.repositories:
            raise ClientError({"Error": {"Code": "RepositoryNotFoundException"}}, "Delete")
        self.repositories.remove(repositoryName)
        self.deleted.append(repositoryName)


def _reclaim(s3: FakeS3, ecr: _DeletingEcr, now: datetime = NOW) -> tuple[list[str], Any]:
    s3_any: Any = s3
    liveness = janitor._PinLiveness(s3_any, RECLAIMING, now)  # pyright: ignore[reportPrivateUsage]
    scan = janitor.Scan("artifacts")
    return janitor.reclaim_artifacts(s3_any, ecr, RECLAIMING, now, liveness, scan), scan


def _state(s3: FakeS3, artifact_id: str) -> str:
    return _read(s3, artifact_key(artifact_id))["state"]


async def test_an_idle_unpinned_artifact_is_deleted_and_can_no_longer_be_pinned() -> None:
    s3 = FakeS3()
    _artifact(s3, "a1", last_acquired_at=IDLE, published_at=IDLE)
    _artifact(s3, "a2", last_acquired_at=IDLE, published_at=IDLE)
    ecr = _DeletingEcr("behaviors/artifacts/a1", "behaviors/artifacts/a2")
    reclaimed, scan = _reclaim(s3, ecr)
    assert sorted(reclaimed) == ["a1", "a2"] and not scan.failures
    assert sorted(ecr.deleted) == ["behaviors/artifacts/a1", "behaviors/artifacts/a2"]
    assert _state(s3, "a1") == "reclaimed" and _read(s3, artifact_key("a1"))["reclaimed_at"]
    with pytest.raises(PinError, match="reclaimed, not published"):
        await _pins(s3).pin(_prepared(), purpose="sweep")


def test_what_is_pinned_used_or_still_being_written_is_kept() -> None:
    s3 = FakeS3()
    _pin_record(s3, "live")
    _pin_record(s3, "over", state="released", ended_at=IDLE)
    _artifact(s3, "pinned", last_acquired_at=IDLE, published_at=IDLE, references=["live"])
    _artifact(s3, "recent", last_acquired_at=(NOW - timedelta(days=6)).isoformat())
    _artifact(s3, "writing", state="writing", published_at=None, last_acquired_at=None)
    _artifact(s3, "released", last_acquired_at=IDLE, published_at=IDLE, references=["over"])
    ecr = _DeletingEcr(*(f"behaviors/artifacts/{a}" for a in ("pinned", "recent", "released")))
    reclaimed, _ = _reclaim(s3, ecr)
    assert reclaimed == ["released"], "only a released pin's artifact, idle, goes"
    assert {a: _state(s3, a) for a in ("pinned", "recent", "writing")} == {
        "pinned": "published",
        "recent": "published",
        "writing": "writing",
    }


def test_a_pin_that_lands_between_the_read_and_the_decision_wins() -> None:
    """The janitor reads an idle, unpinned record; before its conditional write, a driver's pin
    acquires the artifact. The janitor's write then fails, and nothing is deleted."""
    s3 = FakeS3()
    _pin_record(s3, "p1", state="pending")
    _artifact(s3, "a1", last_acquired_at=IDLE, published_at=IDLE)
    ecr = _DeletingEcr("behaviors/artifacts/a1")

    def acquire_first(key: str, body: bytes) -> None:
        if key == artifact_key("a1") and json.loads(body)["state"] == "reclaiming":
            s3.before_put = None
            record = _read(s3, key)
            record["references"] = ["p1"]
            s3.put_object(Bucket="records", Key=key, Body=json.dumps(record).encode())

    s3.before_put = acquire_first
    reclaimed, scan = _reclaim(s3, ecr)
    assert reclaimed == [] and not scan.failures and ecr.deleted == []
    record = _read(s3, artifact_key("a1"))
    assert record["state"] == "published" and record["references"] == ["p1"]


def test_a_reclamation_left_partway_is_finished_by_the_next_pass() -> None:
    s3 = FakeS3()
    _artifact(s3, "a1", state="reclaiming", reclaim_started_at=IDLE)
    _artifact(s3, "a2", state="reclaiming", reclaim_started_at=IDLE)
    ecr = _DeletingEcr("behaviors/artifacts/a1")  # a2's repository is already gone
    reclaimed, scan = _reclaim(s3, ecr)
    assert sorted(reclaimed) == ["a1", "a2"] and not scan.failures
    assert ecr.deleted == ["behaviors/artifacts/a1"]


def test_a_failed_artifact_is_deleted_once_idle() -> None:
    s3 = FakeS3()
    _artifact(s3, "old", state="failed", failed_at=IDLE, published_at=None, last_acquired_at=None)
    _artifact(s3, "new", state="failed", failed_at=NOW.isoformat(), published_at=None)
    ecr = _DeletingEcr("behaviors/artifacts/old", "behaviors/artifacts/new")
    reclaimed, _ = _reclaim(s3, ecr)
    assert reclaimed == ["old"] and ecr.deleted == ["behaviors/artifacts/old"]


def test_the_janitor_deletes_only_where_the_installation_enables_it() -> None:
    for settings, kept in ((SETTINGS, True), (RECLAIMING, False)):
        s3 = FakeS3()
        _artifact(s3, "a1", last_acquired_at=IDLE, published_at=IDLE)
        ecr = _DeletingEcr("behaviors/artifacts/a1")
        s3_any: Any = s3
        ec2: Any = _NoHosts()
        ssm: Any = _Heartbeats()
        janitor.run(ec2, ssm, s3_any, settings, NOW, ecr=ecr, time_left=lambda: 120.0)
        assert (ecr.deleted == []) is kept
        report = json.loads(s3.objects[names.RECLAMATION_REPORT_KEY][0])
        assert report["mode"] == ("report" if kept else "delete")
        assert [e["artifact_id"] for e in report["eligible"]] == (["a1"] if kept else [])
