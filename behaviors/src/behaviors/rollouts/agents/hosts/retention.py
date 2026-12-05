"""Retention: what keeps stored artifacts, and when the rest may be deleted.

An *artifact* is the unit a provider's store keeps for one build: every image of one prepared
environment (`StoredImage.artifact_id`). Artifacts are kept by *pins* and deleted by a janitor
once nothing keeps them; a provider's own copies (a VM snapshot) are only caches of them.

A pin names what it keeps (a prepared environment's artifacts, or a set of artifacts), why
(`purpose`), who made it (`owner`, a label for people), and until when (`expires_at`; None until
released). Its states:

- `pending`: written, and still checking that every artifact it names can be kept (published,
  and not being reclaimed). Live until `pending_until`, plus the clock-skew margin; a driver
  completes a pin only before `pending_until` less the margin, so the two never overlap.
- `active`: complete. Live until `expires_at` (plus the margin), or until released.
- `released`: ended by its owner. `abandoned`: never completed, ended by its driver or by the
  janitor after its deadline. Both are terminal: a pin never becomes live again.

To keep something longer, make a new pin and release the old one; pins aren't extended.

An artifact may be reclaimed when it is published, no live pin references it, and its last use
is older than the installation's idle period (`is_reclaimable`). How a provider records pins and
settles a janitor deleting an artifact while a driver pins it is the provider's own; the module
that implements `Retention` for it says how.

Implementation: `modal_vm.store.ModalStore`.
"""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from behaviors.rollouts.agents.containers.errors import ContainerError
from behaviors.rollouts.agents.containers.prepared import PreparedEnvironment

PENDING_FOR = timedelta(minutes=10)
"""How long a pin may stay pending before it can be abandoned."""
CLOCK_SKEW = timedelta(minutes=2)
"""How far apart two machines' clocks may be: deadlines are moved by it in the safe direction."""
DEFAULT_IDLE = timedelta(days=7)
"""How long an unpinned artifact is kept after its last use, unless an installation says."""


class PinError(ContainerError):
    """A pin couldn't be made: an artifact it names isn't published, is being reclaimed, or the
    pin missed its deadline. Nothing is left pinned then."""


class PinState(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    RELEASED = "released"
    ABANDONED = "abandoned"


@dataclass(frozen=True)
class Pin:
    """A pin as recorded.

    Attributes:
        pin_id: Its identifier, unique in the installation.
        artifacts: The artifacts it keeps.
        purpose: Why, for people.
        owner: Who made it, for people.
        created_at: When it was written.
        pending_until: The deadline to complete it.
        expires_at: When an active pin stops keeping its artifacts (None: until released).
        state: Its recorded state; an active pin past `expires_at` is still `active`, and not
            live (`pin_is_live`).
    """

    pin_id: str
    artifacts: tuple[str, ...]
    purpose: str
    owner: str
    created_at: datetime
    pending_until: datetime
    expires_at: datetime | None
    state: PinState


def pin_is_live(pin: Pin, now: datetime, *, skew: timedelta = CLOCK_SKEW) -> bool:
    """Whether a pin still keeps its artifacts: pending within its deadline, or active and not
    past its expiry, each plus the clock-skew margin. Released and abandoned pins never are."""
    if pin.state is PinState.PENDING:
        return now < pin.pending_until + skew
    if pin.state is PinState.ACTIVE:
        return pin.expires_at is None or now < pin.expires_at + skew
    return False


@dataclass(frozen=True)
class ArtifactUse:
    """What reclamation needs to know of an artifact.

    Attributes:
        artifact_id: The artifact.
        published: Whether its record says it is complete.
        last_used_at: Its last recorded use (or its publication), or None if unknown; an
            artifact with no known use is never reclaimed.
    """

    artifact_id: str
    published: bool
    last_used_at: datetime | None


def is_reclaimable(
    artifact: ArtifactUse,
    pins: Iterable[Pin],
    now: datetime,
    *,
    idle: timedelta = DEFAULT_IDLE,
    skew: timedelta = CLOCK_SKEW,
) -> bool:
    """Whether an artifact may be deleted: published, idle for at least `idle`, and referenced
    by no live pin."""
    if not artifact.published or artifact.last_used_at is None:
        return False
    if now - artifact.last_used_at < idle:
        return False
    return not any(
        artifact.artifact_id in pin.artifacts and pin_is_live(pin, now, skew=skew) for pin in pins
    )


def reclaimable(
    artifacts: Iterable[ArtifactUse],
    pins: Iterable[Pin],
    now: datetime,
    *,
    idle: timedelta = DEFAULT_IDLE,
    skew: timedelta = CLOCK_SKEW,
) -> list[str]:
    """The IDs of the artifacts `is_reclaimable` allows deleting, in order."""
    pins = list(pins)
    return [
        artifact.artifact_id
        for artifact in artifacts
        if is_reclaimable(artifact, pins, now, idle=idle, skew=skew)
    ]


def artifacts_of(target: PreparedEnvironment | Collection[str]) -> tuple[str, ...]:
    """The artifacts a pin of `target` keeps: a prepared environment's stored artifacts, or the
    given artifact IDs. Raises `PinError` for nothing to keep."""
    if isinstance(target, PreparedEnvironment):
        if not target.stored:
            raise PinError(
                "only an environment whose images are stored artifacts can be pinned; prepare "
                "it with a provider that stores images"
            )
        ids = {stored.artifact_id for stored in target.stored_by_name().values()}
    else:
        if isinstance(target, str):
            raise TypeError("pin a collection of artifact IDs, not one string")
        ids = set(target)
    if not ids:
        raise PinError("a pin needs at least one artifact")
    return tuple(sorted(ids))


def utc_now() -> datetime:
    return datetime.now(UTC)


class Retention(Protocol):
    """The pins of one installation's store."""

    async def pin(
        self,
        target: PreparedEnvironment | Collection[str],
        *,
        purpose: str,
        owner: str = "behaviors",
        expires_at: datetime | None = None,
    ) -> Pin:
        """Pin a prepared environment's artifacts, or the given ones, until `expires_at` (None:
        until released), and return the active pin. Raises `PinError` when an artifact can't be
        kept (it isn't published, or is being reclaimed) or the pin missed its deadline; the pin
        is abandoned then."""
        ...

    async def release(self, pin_id: str) -> bool:
        """Release an active pin. True once it is released (also if it already was); False for
        a pin that is pending, abandoned or doesn't exist."""
        ...

    async def get(self, pin_id: str) -> Pin | None:
        """The pin, or None if there is no such pin."""
        ...
