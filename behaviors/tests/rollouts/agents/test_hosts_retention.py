"""Retention's rules, without a store: when a pin keeps its artifacts, and which artifacts may be
reclaimed."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from behaviors.rollouts.agents.containers import PreparedEnvironment, ProviderPolicy, StoredImage
from behaviors.rollouts.agents.containers.policy import admit
from behaviors.rollouts.agents.hosts import (
    ArtifactUse,
    Pin,
    PinError,
    PinState,
    artifacts_of,
    is_reclaimable,
    pin_is_live,
    reclaimable,
)
from behaviors.rollouts.agents.hosts.retention import CLOCK_SKEW

from .env_specs import compose_spec

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
CONFIG = "sha256:" + "12" * 32
MANIFEST = "sha256:" + "34" * 32


def _pin(state: PinState, **changes: Any) -> Pin:
    fields: dict[str, Any] = {
        "pin_id": "p1",
        "artifacts": ("a1",),
        "purpose": "sweep",
        "owner": "me",
        "created_at": NOW - timedelta(minutes=5),
        "pending_until": NOW + timedelta(minutes=5),
        "expires_at": None,
        "state": state,
        **changes,
    }
    return Pin(**fields)


def test_a_pending_pin_is_live_until_its_deadline_plus_the_skew() -> None:
    pending = _pin(PinState.PENDING)
    assert pin_is_live(pending, NOW)
    deadline = pending.pending_until
    assert pin_is_live(pending, deadline + CLOCK_SKEW - timedelta(seconds=1))
    assert not pin_is_live(pending, deadline + CLOCK_SKEW)


def test_an_active_pin_is_live_until_it_expires_or_is_released() -> None:
    assert pin_is_live(_pin(PinState.ACTIVE), NOW + 1000 * DAY), "no expiry: until released"
    expiring = _pin(PinState.ACTIVE, expires_at=NOW + DAY)
    assert pin_is_live(expiring, NOW + DAY)
    assert not pin_is_live(expiring, NOW + DAY + CLOCK_SKEW)
    for ended in (PinState.RELEASED, PinState.ABANDONED):
        assert not pin_is_live(_pin(ended), NOW)


@pytest.mark.parametrize(
    ("artifact", "pins", "expected"),
    [
        (ArtifactUse("a1", True, NOW - 8 * DAY), [], True),
        (ArtifactUse("a1", True, NOW - 6 * DAY), [], False),
        (ArtifactUse("a1", False, NOW - 8 * DAY), [], False),
        (ArtifactUse("a1", True, None), [], False),
        (ArtifactUse("a1", True, NOW - 8 * DAY), [_pin(PinState.ACTIVE)], False),
        (ArtifactUse("a1", True, NOW - 8 * DAY), [_pin(PinState.PENDING)], False),
        (ArtifactUse("a1", True, NOW - 8 * DAY), [_pin(PinState.RELEASED)], True),
        (ArtifactUse("a1", True, NOW - 8 * DAY), [_pin(PinState.ACTIVE, artifacts=("a2",))], True),
    ],
    ids=[
        "idle-unpinned",
        "recently-used",
        "unpublished",
        "never-used",
        "active-pin",
        "pending-pin",
        "released-pin",
        "pin-of-another",
    ],
)
def test_an_artifact_is_reclaimable_when_published_idle_and_unpinned(
    artifact: ArtifactUse, pins: list[Pin], expected: bool
) -> None:
    assert is_reclaimable(artifact, pins, NOW) is expected


def test_the_idle_period_is_the_installations() -> None:
    uses = [ArtifactUse("a1", True, NOW - timedelta(minutes=2)), ArtifactUse("a2", True, NOW)]
    assert reclaimable(uses, [], NOW, idle=timedelta(minutes=1)) == ["a1"]
    assert reclaimable(uses, [], NOW) == []


def test_a_pin_keeps_a_prepared_environments_artifacts_or_the_given_ones() -> None:
    spec = compose_spec(
        "services:\n"
        "  a:\n    image: alpine@sha256:" + "ab" * 32 + "\n    network_mode: none\n"
        "  b:\n    image: alpine@sha256:" + "ab" * 32 + "\n    network_mode: none\n"
    )
    stored = StoredImage("modal-volume:images", "a1", MANIFEST, CONFIG)
    prepared = PreparedEnvironment(
        spec=spec,
        admitted=admit(spec, ProviderPolicy()),
        platform="linux/amd64",
        images={"a": CONFIG, "b": CONFIG},
        stored={"a": stored, "b": stored},
    )
    assert artifacts_of(prepared) == ("a1",)
    assert artifacts_of({"b", "a"}) == ("a", "b")
    with pytest.raises(PinError, match="at least one"):
        artifacts_of([])
    unstored = PreparedEnvironment(
        spec=spec, admitted=prepared.admitted, platform="linux/amd64", images=prepared.images
    )
    with pytest.raises(PinError, match="stored artifacts"):
        artifacts_of(unstored)
