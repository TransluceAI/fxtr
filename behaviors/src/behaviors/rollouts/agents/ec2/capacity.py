"""Host capacity: one authoritative record of every instance a driver process may have running.

Every lease a driver makes (build and runtime hosts alike) charges its hosts to a
`CapacityRegistry`. The registry's unit is an `Allocation`: one possible instance. An allocation
is reserved before its launch request is sent, then bound to exactly one launch identity (the
client token and subnet; EC2's idempotency is per token and, with a subnet, per zone). Retrying
that identity keeps the same charge; any other launch (another zone, another attempt after a
refusal) needs a new allocation, which waits for the budget like any other, while the old one
stays charged for as long as its outcome is unknown.

An allocation is one record for its whole life: reserved, launching, running, terminating, and
after its caller has gone (detached) until it is released. Usage is computed from the records.
An allocation is released only when:

- it was never used: no request was ever sent with it, and its caller has detached;
- its launch was refused definitively, with no request in flight and no earlier attempt whose
  outcome was unknown;
- its instance is known to be terminated (EC2 reports `terminated`, or no longer knows it).

Cancellation, a cleanup failure, and elapsed time release nothing by themselves. A detached
allocation still charged is reconciled against EC2 through an `Inspector`: an instance it knows is
checked a few minutes after detaching and then periodically; an uncertain launch with no known
instance is looked up by its client token only once the host's own power-off timer and the janitor
should have acted (`expires-at` plus `RETENTION_SLACK`). The evidence that releases it is decided
in one place (`_evidence`), and it is conservative:

- EC2 reporting the instance `terminated` releases it at once;
- EC2 not finding the instance, or nothing for the token, proves nothing on its own (listings are
  eventually consistent, and an instance can be unknown by id for a while after launch). It
  counts only after the expiry backstop, and only once it has been seen `ABSENCES_TO_RELEASE`
  times in a row, a check interval apart.

Without an inspector, such allocations are never released.

Hosts that need each other (a runtime host and its egress relay) are reserved together
(`hold_together`): one place in the queue, granted when the budget admits all of them at once.
Reserving them one after another would let callers each hold part of what they need while
waiting, behind one another, for the rest. For the same reason a member's launch that EC2
refuses doesn't give its vCPUs back to the queue while the others are held: they stay charged
for the launch that replaces it (`reserve(..., replacing=...)`), which is granted at once.

The registry is in-process and single-threaded (AnyIO tasks): records change only between awaits,
and a reconciliation applies its result to one record, and only if the record hasn't changed
since the check began (its revision). Allocation ids are never reused, and repeated observations
are harmless.
"""

import itertools
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

import anyio

from behaviors.rollouts.agents.containers.errors import ContainerError
from behaviors.rollouts.agents.ec2 import names

logger = logging.getLogger(__name__)

# After a host's `expires-at`: its own timer powers it off then (and the instance terminates), and
# the janitor, running every few minutes, terminates whatever is still there.
RETENTION_SLACK = timedelta(minutes=2 * names.JANITOR_RATE_MINUTES + 5)
# How often a detached allocation whose instance isn't confirmed terminated is checked.
RECHECK_INTERVAL = timedelta(minutes=names.JANITOR_RATE_MINUTES)
# Consecutive checks after the expiry backstop that must find nothing before absence counts.
ABSENCES_TO_RELEASE = 2


class AdmissionError(ContainerError):
    """A host can't be admitted: it exceeds the whole budget, or unconfirmed hosts block it."""


@dataclass(frozen=True)
class InstanceShape:
    """An instance type's capacity and the image platform it runs, as `DescribeInstanceTypes`
    reports them."""

    instance_type: str
    vcpus: int
    memory_mb: int
    platform: str = "linux/amd64"


class Inspector(Protocol):
    """What EC2 says now, for reconciliation."""

    async def instance_state(self, instance_id: str) -> str | None:
        """The instance's state name, or None when EC2 doesn't know it (long gone)."""
        ...

    async def instances_for_token(self, token: str) -> list[tuple[str, str]]:
        """Every instance launched with `token`, with its state, terminated ones included."""
        ...


@dataclass(eq=False)
class _Party:
    """Allocations reserved together (`CapacityRegistry.hold_together`), for as long as their
    holder holds them."""

    open: bool = True
    # vCPUs of members whose launch was refused, kept charged for the launches replacing them.
    spare: int = 0


@dataclass(eq=False)
class Allocation:
    """One possible instance's charge on the budget. Change it only through its registry."""

    id: int
    shape: InstanceShape
    registry: "CapacityRegistry | None" = field(default=None, repr=False)
    # What it was reserved together with, if anything.
    party: _Party | None = field(default=None, repr=False)
    # The launch identity, bound once before the first request.
    lease_id: str = ""
    token: str = ""
    subnet: str = ""
    expires_at: datetime | None = None
    # What is known about the launch.
    in_flight: bool = False  # a request was sent and hasn't been answered (or was abandoned)
    uncertain: bool = False  # some request's outcome is unknown
    refused: bool = False  # a request was refused outright
    instance_id: str = ""
    terminated: bool = False
    # The caller holding it; once detached, only reconciliation can release it.
    attached: bool = True
    released_because: str = ""
    revision: int = 0
    next_check: datetime | None = None
    checking: bool = False
    absences: int = 0  # consecutive checks after the backstop that found nothing

    @property
    def released(self) -> bool:
        return bool(self.released_because)

    def describe(self) -> str:
        if self.instance_id:
            return self.instance_id
        if self.token:
            return f"the launch with client token {self.token} (outcome unknown)"
        return f"allocation {self.id}"


@dataclass
class CapacityRegistry:
    """An in-process vCPU budget over `Allocation` records, with launch pacing; first come, first
    served (see the module docstring).

    Attributes:
        max_vcpus: The most vCPUs this process's possible instances may hold at once.
        inspector: Reconciles detached allocations against EC2; None never releases them.
        min_launch_interval_s: The least time between two reservations, which spaces out
            launches (and the API calls each makes).
        report: Told when a reservation starts waiting, and why.
        now: The wall clock, which `expires-at` is measured on.
    """

    max_vcpus: int
    inspector: Inspector | None = None
    min_launch_interval_s: float = 1.0
    report: Callable[[str], None] = field(default=lambda _: None)
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    _records: dict[int, Allocation] = field(default_factory=dict[int, Allocation])
    _ids: "itertools.count[int]" = field(default_factory=lambda: itertools.count(1))
    _queue: list[int] = field(default_factory=list[int])
    _parties: list[_Party] = field(default_factory=list[_Party])
    _changed: anyio.Event | None = None  # created lazily: an Event needs a running event loop
    _last_grant: float | None = None

    # --- reserving -----------------------------------------------------------------------------

    @asynccontextmanager
    async def hold(self, shape: InstanceShape) -> AsyncIterator[Allocation]:
        """Reserve an allocation for the block; detach it on the way out (it stays charged until
        a release condition holds)."""
        allocation = await self.reserve(shape)
        try:
            yield allocation
        finally:
            self.detach(allocation)

    @asynccontextmanager
    async def hold_together(
        self, shapes: Sequence[InstanceShape]
    ) -> AsyncIterator[tuple[Allocation, ...]]:
        """Reserve an allocation for each of `shapes` at once, for the block: nothing is charged
        until the budget admits them all, so a caller never holds some while waiting for the
        rest. While the block holds them, a member's refused launch keeps its vCPUs charged for
        its replacement (see `reserve`). Each is detached on the way out."""
        party = _Party()
        allocations = await self._reserve(tuple(shapes), party)
        self._parties.append(party)
        try:
            yield allocations
        finally:
            party.open = False
            party.spare = 0
            self._parties.remove(party)
            for allocation in allocations:
                self.detach(allocation)
            self._notify()

    async def reserve(
        self, shape: InstanceShape, *, replacing: Allocation | None = None
    ) -> Allocation:
        """Wait until the budget admits a host of `shape`, then charge an attached allocation
        for it. The caller must `detach` it when done with it.

        `replacing` is the allocation whose launch this one's takes over, once that one is
        settled. If it was reserved together with others still held and its launch was refused,
        its vCPUs were kept, and this is granted from them without waiting."""
        party = replacing.party if replacing is not None else None
        if party is not None and not party.open:
            party = None
        if party is not None and party.spare >= shape.vcpus:
            party.spare -= shape.vcpus
            return self._charge(next(self._ids), shape, party)
        (allocation,) = await self._reserve((shape,), party)
        return allocation

    async def _reserve(
        self, shapes: tuple[InstanceShape, ...], party: _Party | None
    ) -> tuple[Allocation, ...]:
        vcpus = sum(shape.vcpus for shape in shapes)
        if len(shapes) == 1:
            what = f"a {vcpus}-vCPU host"
            described = f"a {shapes[0].instance_type} host ({vcpus} vCPUs) exceeds"
        else:
            kinds = ", ".join(shape.instance_type for shape in shapes)
            what = f"hosts of {vcpus} vCPUs together"
            described = f"hosts reserved together ({kinds}: {vcpus} vCPUs) exceed"
        if vcpus > self.max_vcpus:
            raise AdmissionError(f"{described} the whole budget of {self.max_vcpus} vCPUs")
        ticket = next(self._ids)
        self._queue.append(ticket)
        try:
            await self._wait_for_turn(ticket, vcpus, what)
        finally:
            self._queue.remove(ticket)
            self._notify()
        allocations = tuple(
            self._charge(ticket if index == 0 else next(self._ids), shape, party)
            for index, shape in enumerate(shapes)
        )
        self._last_grant = anyio.current_time()
        return allocations

    def _charge(self, id: int, shape: InstanceShape, party: _Party | None) -> Allocation:
        allocation = Allocation(id=id, shape=shape, registry=self, party=party)
        self._records[id] = allocation
        return allocation

    def in_use(self) -> int:
        """vCPUs charged now: every allocation not released, and what refused launches left
        for their replacements among hosts held together."""
        allocated = sum(a.shape.vcpus for a in self._records.values() if not a.released)
        return allocated + sum(party.spare for party in self._parties)

    def charged(self) -> list[Allocation]:
        return [a for a in self._records.values() if not a.released]

    # --- observations --------------------------------------------------------------------------

    def bind(
        self,
        allocation: Allocation,
        *,
        lease_id: str,
        token: str,
        subnet: str,
        expires_at: datetime,
    ) -> None:
        """Bind the allocation to its one launch identity, before the first request."""
        self._check(allocation)
        if allocation.token and (allocation.token, allocation.subnet) != (token, subnet):
            raise ValueError(
                f"allocation {allocation.id} is bound to launch {allocation.token}; another "
                "launch needs its own allocation"
            )
        if allocation.released:
            raise ValueError(f"allocation {allocation.id} was released; reserve another")
        allocation.lease_id, allocation.token, allocation.subnet = lease_id, token, subnet
        allocation.expires_at = expires_at
        self._changed_record(allocation)

    def sending(self, allocation: Allocation) -> None:
        """A request with the allocation's identity is about to be sent."""
        self._require_bound(allocation)
        if allocation.released:
            raise ValueError(f"allocation {allocation.id} was released; reserve another")
        allocation.in_flight = True
        self._changed_record(allocation)

    def uncertain(self, allocation: Allocation) -> None:
        """The request's outcome is unknown: it may have created the instance."""
        self._require_bound(allocation)
        allocation.in_flight = False
        allocation.uncertain = True
        self._changed_record(allocation)

    def refused(self, allocation: Allocation) -> None:
        """EC2 refused the request outright (which says nothing about earlier attempts)."""
        self._require_bound(allocation)
        allocation.in_flight = False
        allocation.refused = True
        self._changed_record(allocation)

    def launched(self, allocation: Allocation, instance_id: str) -> None:
        """EC2 named the allocation's instance."""
        self._require_bound(allocation)
        if allocation.instance_id and allocation.instance_id != instance_id:
            raise ValueError(
                f"allocation {allocation.id} already has {allocation.instance_id}, not "
                f"{instance_id}: one launch identity makes one instance"
            )
        allocation.in_flight = False
        allocation.instance_id = instance_id
        self._changed_record(allocation)

    def terminated(self, allocation: Allocation) -> None:
        """EC2 reports the allocation's instance terminated."""
        self._check(allocation)
        allocation.terminated = True
        self._changed_record(allocation)

    def detach(self, allocation: Allocation) -> None:
        """The caller is done with the allocation; it stays charged until released."""
        self._check(allocation)
        if not allocation.attached:
            return
        allocation.attached = False
        if allocation.instance_id:
            allocation.next_check = self.now() + RECHECK_INTERVAL
        elif allocation.expires_at is not None:
            allocation.next_check = allocation.expires_at + RETENTION_SLACK
        else:
            allocation.next_check = self.now()
        self._changed_record(allocation)
        if not allocation.released:
            logger.warning(
                "keeping %d vCPUs charged for %s: its termination is unconfirmed (checked from "
                "%s UTC)",
                allocation.shape.vcpus,
                allocation.describe(),
                f"{allocation.next_check:%H:%M:%S}",
            )

    # --- reconciliation ------------------------------------------------------------------------

    async def reconcile(self) -> None:
        """Check every detached, still-charged allocation that is due, against EC2."""
        if self.inspector is None:
            return
        now = self.now()
        due = [
            a
            for a in self._records.values()
            if not a.released
            and not a.attached
            and not a.checking
            and a.next_check is not None
            and a.next_check <= now
        ]
        for allocation in due:
            await self._check_against_ec2(allocation, self.inspector)

    async def _check_against_ec2(self, allocation: Allocation, inspector: Inspector) -> None:
        revision = allocation.revision
        allocation.checking = True
        found_instance = ""
        state: str | None = None
        try:
            if allocation.instance_id:
                state = await inspector.instance_state(allocation.instance_id)
            else:
                found = await inspector.instances_for_token(allocation.token)
                if found:
                    found_instance, state = found[0]
            failed = False
        except Exception as exc:
            logger.warning("couldn't check %s against EC2: %s", allocation.describe(), exc)
            failed = True
        finally:
            allocation.checking = False
            self._notify()  # waiters skipped this record while it was being checked
        if allocation.revision != revision or allocation.released:
            return  # something else was learned meanwhile; the next check starts from that
        if found_instance and not allocation.instance_id:
            allocation.instance_id = found_instance
        if not failed and self._evidence(allocation, state):
            allocation.terminated = True
        else:
            allocation.next_check = self.now() + RECHECK_INTERVAL
        self._changed_record(allocation)

    def _evidence(self, allocation: Allocation, state: str | None) -> bool:
        """Whether this check's answer (`state`, None when EC2 found nothing) proves the
        allocation's instance gone; it records the absences that count toward that."""
        if state == "terminated":
            return True
        if state is not None:
            allocation.absences = 0
            return False
        backstop = (
            allocation.expires_at + RETENTION_SLACK if allocation.expires_at is not None else None
        )
        if backstop is None or self.now() < backstop:
            allocation.absences = 0  # too early for absence to mean anything
            return False
        allocation.absences += 1
        return allocation.absences >= ABSENCES_TO_RELEASE

    # --- internals -----------------------------------------------------------------------------

    def _check(self, allocation: Allocation) -> None:
        """Reject an allocation this registry didn't grant: every observation is about one exact
        record. A released allocation may already have been dropped; its id is never reused."""
        stored = self._records.get(allocation.id)
        if allocation.registry is not self or (
            stored is not allocation and not (stored is None and allocation.released)
        ):
            raise ValueError(f"allocation {allocation.id} isn't this registry's")

    def _drop(self, allocation: Allocation) -> None:
        if self._records.get(allocation.id) is allocation:
            del self._records[allocation.id]

    def _require_bound(self, allocation: Allocation) -> None:
        self._check(allocation)
        if not allocation.token:
            raise ValueError(f"allocation {allocation.id} has no launch identity yet")

    def _changed_record(self, allocation: Allocation) -> None:
        allocation.revision += 1
        if allocation.released:
            if not allocation.attached:
                self._drop(allocation)
            return
        reason = ""
        if allocation.terminated:
            reason = "terminated"
        elif not allocation.token and not allocation.attached:
            reason = "never used"
        elif (
            allocation.refused
            and not allocation.uncertain
            and not allocation.in_flight
            and not allocation.instance_id
        ):
            reason = "refused"
        if reason:
            allocation.released_because = reason
            party = allocation.party
            if reason == "refused" and party is not None and party.open:
                party.spare += allocation.shape.vcpus  # kept for the launch that replaces it
            self._notify()
        if allocation.released and not allocation.attached:
            # Nothing can change it any more: its holder is gone, and a released allocation
            # takes no further observations.
            self._drop(allocation)

    async def _wait_for_turn(self, ticket: int, vcpus: int, what: str) -> None:
        """Wait until `ticket` is first in the queue and the budget admits `vcpus` more
        (`what` says for which hosts, for errors)."""
        reported = False
        while True:
            await self.reconcile()
            unconfirmed = [a for a in self.charged() if not a.attached]
            stuck = sum(a.shape.vcpus for a in unconfirmed)
            if stuck + vcpus > self.max_vcpus:
                hosts = "; ".join(
                    f"{a.describe()} (checked again from {a.next_check:%H:%M:%S} UTC)"
                    if a.next_check is not None
                    else a.describe()
                    for a in unconfirmed
                )
                raise AdmissionError(
                    f"hosts whose termination is unconfirmed hold {stuck} of {self.max_vcpus} "
                    f"vCPUs, so {what} can't be admitted until they are "
                    f"confirmed gone ({hosts}); check them in the EC2 console, or wait"
                )
            wake_in: float | None = None
            if self._queue[0] == ticket and self.in_use() + vcpus <= self.max_vcpus:
                since = (
                    anyio.current_time() - self._last_grant
                    if self._last_grant is not None
                    else None
                )
                if since is None or since >= self.min_launch_interval_s:
                    return
                wake_in = self.min_launch_interval_s - since
            elif not reported:
                self.report(
                    f"waiting for host capacity: {self.in_use()} of {self.max_vcpus} vCPUs in use, "
                    f"{self._queue.index(ticket)} ahead in the queue"
                )
                reported = True
            checks = [
                a.next_check for a in unconfirmed if a.next_check is not None and not a.checking
            ]
            if checks and self.inspector is not None:
                seconds = max((min(checks) - self.now()).total_seconds(), 0.0)
                wake_in = seconds if wake_in is None else min(wake_in, seconds)
            if self._changed is None:
                self._changed = anyio.Event()
            changed = self._changed
            with anyio.move_on_after(wake_in if wake_in is not None else float("inf")):
                await changed.wait()

    def _notify(self) -> None:
        if self._changed is not None:
            self._changed.set()
            self._changed = None
