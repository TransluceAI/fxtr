"""The Modal store's janitor (`janitor.py`), against the fake Modal client: what it reclaims,
what keeps an artifact, a pin that appears while it waits, and its upkeep of pins and of builds
that never published."""

import json
from datetime import timedelta
from typing import Any

import pytest

from behaviors.rollouts.agents.hosts import HostImage, PinState
from behaviors.rollouts.agents.hosts.images import SnapshotRecord
from behaviors.rollouts.agents.modal_vm import janitor
from behaviors.rollouts.agents.modal_vm.janitor import reclaim_once
from behaviors.rollouts.agents.modal_vm.store import (
    ArtifactRecord,
    ModalStore,
    artifact_dir,
    snapshot_cache_key,
)

from .fake_modal import FakeModal

pytestmark = pytest.mark.anyio

DIGESTS = ("sha256:" + "aa" * 32, "sha256:" + "bb" * 32)
DAY = timedelta(days=1)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> FakeModal:
    world = FakeModal()
    world.install(monkeypatch)
    return world


def _store(world: FakeModal) -> ModalStore:
    return ModalStore(volume_name="images", dict_name="images", clock=lambda: world.now)


async def _artifact(world: FakeModal, store: ModalStore, artifact_id: str) -> None:
    """A published artifact with a layout, a build entry and a cached snapshot."""
    world.volume("images").write(f"{artifact_dir(artifact_id)}/blobs/sha256/{'cc' * 32}", b"x")
    await store.publish(
        ArtifactRecord(artifact_id, f"key-{artifact_id}", world.now, {"agent": DIGESTS}, {})
    )
    await store.remember_build(f"key-{artifact_id}", artifact_id)
    await store.cache_snapshot(
        snapshot_cache_key([DIGESTS]), SnapshotRecord(HostImage("modal", f"im-{artifact_id}"), {})
    )


def _exists(world: FakeModal, artifact_id: str) -> bool:
    return any(
        path.startswith(artifact_dir(artifact_id) + "/") for path in world.volume("images").files
    )


async def test_an_idle_unpinned_artifact_is_reclaimed_with_its_caches(world: FakeModal) -> None:
    store = _store(world)
    await _artifact(world, store, "old")
    world.now += 8 * DAY
    report = await reclaim_once(store, grace_s=0)
    assert report.reclaimed == ["old"] and not report.failures
    assert not _exists(world, "old")
    assert world.deleted_images == ["im-old"], "its cached snapshot is deleted from Modal"
    assert world.dicts["images"] == {}, "its snapshot, build entry and claim are gone"


async def test_a_recently_used_artifact_is_kept(world: FakeModal) -> None:
    store = _store(world)
    await _artifact(world, store, "used")
    world.now += 6 * DAY
    await store.touch("used")
    world.now += 6 * DAY
    assert (await reclaim_once(store, grace_s=0)).reclaimed == []
    assert _exists(world, "used")


async def test_a_live_pin_keeps_an_artifact_and_a_released_one_does_not(
    world: FakeModal,
) -> None:
    store = _store(world)
    await _artifact(world, store, "kept")
    pin = await store.pin(["kept"], purpose="judging")
    world.now += 30 * DAY
    report = await reclaim_once(store, grace_s=0)
    assert report.reclaimed == [] and _exists(world, "kept")
    assert "reclaim/kept" not in world.dicts["images"], "not even claimed"
    assert await store.release(pin.pin_id)
    assert (await reclaim_once(store, grace_s=0)).reclaimed == ["kept"]


async def test_an_expired_pin_keeps_nothing(world: FakeModal) -> None:
    store = _store(world)
    await _artifact(world, store, "a")
    await store.pin(["a"], purpose="prepare", expires_at=world.now + DAY)
    world.now += 8 * DAY
    assert (await reclaim_once(store, grace_s=0)).reclaimed == ["a"]


async def test_a_pin_written_while_the_janitor_waits_keeps_the_artifact(
    world: FakeModal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A driver that checked for a claim before the janitor made one, and pinned meanwhile."""
    store = _store(world)
    await _artifact(world, store, "raced")
    world.now += 8 * DAY

    async def sleep(seconds: float) -> None:
        assert "reclaim/raced" in world.dicts["images"], "claimed before the wait"
        await store.write_once("pins/late.json", _pin_record("late", "raced", world))
        await store.write_once("pins/late.active", b"")

    monkeypatch.setattr(janitor.anyio, "sleep", sleep)
    report = await reclaim_once(store, grace_s=60)
    assert report.kept == ["raced"] and report.reclaimed == []
    assert _exists(world, "raced") and "reclaim/raced" not in world.dicts["images"]


def _pin_record(pin_id: str, artifact_id: str, world: FakeModal, **changes: Any) -> bytes:
    return json.dumps(
        {
            "pin_id": pin_id,
            "artifacts": [artifact_id],
            "purpose": "sweep",
            "owner": "driver",
            "created_at": world.now.isoformat(),
            "pending_until": (world.now + timedelta(minutes=10)).isoformat(),
            "expires_at": None,
            **changes,
        }
    ).encode()


async def test_a_claim_left_by_a_failed_pass_is_taken_over(world: FakeModal) -> None:
    store = _store(world)
    await _artifact(world, store, "a")
    await store.claim("a")
    world.now += 8 * DAY
    report = await reclaim_once(store, grace_s=0)
    assert report.stale_claims == ["a"] and report.reclaimed == ["a"]


async def test_pending_pins_past_their_deadline_are_abandoned(world: FakeModal) -> None:
    store = _store(world)
    await _artifact(world, store, "a")
    await store.write_once("pins/stuck.json", _pin_record("stuck", "a", world))
    world.now += timedelta(minutes=11)
    report = await reclaim_once(store, grace_s=0)
    assert report.abandoned_pins == [], "not before the deadline plus the skew"
    world.now += timedelta(minutes=2)
    assert (await reclaim_once(store, grace_s=0)).abandoned_pins == ["stuck"]
    pin = await store.get("stuck")
    assert pin is not None and pin.state is PinState.ABANDONED


async def test_pins_that_ended_long_ago_are_deleted(world: FakeModal) -> None:
    store = _store(world)
    await _artifact(world, store, "a")
    ended = await store.pin(["a"], purpose="sweep")
    await store.release(ended.pin_id)
    live = await store.pin(["a"], purpose="sweep")
    world.now += 8 * DAY
    report = await reclaim_once(store, grace_s=0)
    assert report.deleted_pins == [ended.pin_id]
    assert not any(ended.pin_id in path for path in world.volume("images").files)
    assert await store.get(live.pin_id) is not None


async def test_a_build_that_never_published_is_deleted_once_stale(world: FakeModal) -> None:
    store = _store(world)
    world.volume("images").write(f"{artifact_dir('partial')}/index.json", b"{}")
    world.now += DAY
    assert (await reclaim_once(store, grace_s=0)).unpublished_deleted == []
    world.now += 2 * DAY
    assert (await reclaim_once(store, grace_s=0)).unpublished_deleted == ["partial"]
    assert not _exists(world, "partial")
