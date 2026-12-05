"""The capacity registry: one record per possible instance, released only on the agreed
conditions, with reconciliation that never loses a concurrent change."""

from datetime import UTC, datetime, timedelta

import anyio
import pytest

from behaviors.rollouts.agents.ec2.capacity import (
    ABSENCES_TO_RELEASE,
    RECHECK_INTERVAL,
    RETENTION_SLACK,
    AdmissionError,
    Allocation,
    CapacityRegistry,
    InstanceShape,
)

pytestmark = pytest.mark.anyio

LARGE = InstanceShape("m7i.large", 2, 8192)
XLARGE = InstanceShape("m7i.xlarge", 4, 16384)


class _Clock:
    def __init__(self) -> None:
        self.at = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.at


class _Ec2:
    """An inspector: instance states and token listings, with an optional gate a check waits on."""

    def __init__(self) -> None:
        self.states: dict[str, str] = {}
        self.tokens: dict[str, list[tuple[str, str]]] = {}
        self.gate: anyio.Event | None = None
        self.token_gate: anyio.Event | None = None
        self.checks: list[str] = []
        self.error: Exception | None = None

    async def instance_state(self, instance_id: str) -> str | None:
        self.checks.append(instance_id)
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return self.states.get(instance_id)

    async def instances_for_token(self, token: str) -> list[tuple[str, str]]:
        self.checks.append(token)
        if self.token_gate is not None:
            await self.token_gate.wait()
        if self.error is not None:
            raise self.error
        return self.tokens.get(token, [])


def _registry(clock: _Clock, ec2: _Ec2 | None = None, max_vcpus: int = 8) -> CapacityRegistry:
    return CapacityRegistry(max_vcpus, inspector=ec2, min_launch_interval_s=0.0, now=clock)


def _launch(registry: CapacityRegistry, allocation: Allocation, clock: _Clock, n: int = 1) -> None:
    registry.bind(
        allocation,
        lease_id=f"lease-{n}",
        token=f"lease-{n}-0",
        subnet="subnet-a",
        expires_at=clock() + timedelta(hours=1),
    )
    registry.sending(allocation)


# --- release conditions ---------------------------------------------------------------------------


async def test_an_unused_allocation_is_released_when_its_caller_detaches() -> None:
    registry = _registry(_Clock())
    async with registry.hold(LARGE):
        assert registry.in_use() == 2
    assert registry.in_use() == 0


async def test_a_definite_refusal_releases_at_once() -> None:
    clock = _Clock()
    registry = _registry(clock)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.refused(allocation)
        assert allocation.released_because == "refused"
        assert registry.in_use() == 0


async def test_a_refusal_after_an_unknown_outcome_releases_nothing() -> None:
    clock = _Clock()
    registry = _registry(clock)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.uncertain(allocation)  # the first request's reply was lost
        registry.sending(allocation)
        registry.refused(allocation)  # the retry's refusal says nothing about the first
        assert registry.in_use() == 2


async def test_only_termination_releases_a_launched_instance() -> None:
    clock = _Clock()
    registry = _registry(clock)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.launched(allocation, "i-1")
    assert registry.in_use() == 2, "detached, its instance not confirmed terminated"
    registry.terminated(allocation)
    registry.terminated(allocation)  # repeated reports are harmless
    assert registry.in_use() == 0


async def test_cancellation_mid_request_keeps_the_charge() -> None:
    clock = _Clock()
    registry = _registry(clock)
    with anyio.move_on_after(0.05):
        async with registry.hold(LARGE) as allocation:
            _launch(registry, allocation, clock)
            await anyio.sleep_forever()  # the request was abandoned in flight
    assert registry.in_use() == 2


async def test_an_allocation_is_bound_to_one_launch_identity() -> None:
    clock = _Clock()
    registry = _registry(clock)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        with pytest.raises(ValueError, match="needs its own allocation"):
            registry.bind(
                allocation,
                lease_id="lease-1",
                token="lease-1-1",
                subnet="subnet-b",
                expires_at=clock(),
            )
        registry.launched(allocation, "i-1")
        with pytest.raises(ValueError, match="one launch identity makes one instance"):
            registry.launched(allocation, "i-2")


# --- budget ---------------------------------------------------------------------------------------


async def test_reservations_wait_for_the_budget_and_are_granted_in_order() -> None:
    registry = _registry(_Clock(), max_vcpus=4)
    order: list[str] = []
    release = anyio.Event()
    held = anyio.Event()

    async def first() -> None:
        async with registry.hold(XLARGE):
            order.append("first")
            held.set()
            await release.wait()

    async def later(name: str) -> None:
        async with registry.hold(LARGE):
            order.append(name)

    async with anyio.create_task_group() as group:
        group.start_soon(first)
        await held.wait()
        group.start_soon(later, "second")
        await anyio.sleep(0.05)
        group.start_soon(later, "third")
        await anyio.sleep(0.05)
        assert order == ["first"]
        release.set()
    assert order == ["first", "second", "third"]


async def test_a_host_larger_than_the_whole_budget_is_refused_at_once() -> None:
    with pytest.raises(AdmissionError, match="exceeds the whole budget"):
        await _registry(_Clock(), max_vcpus=2).reserve(XLARGE)


# --- hosts reserved together ----------------------------------------------------------------------


async def test_hosts_reserved_together_are_charged_all_at_once_or_not_at_all() -> None:
    """Two callers that each need two hosts never hold one each while waiting for the other."""
    registry = _registry(_Clock(), max_vcpus=6)
    order: list[str] = []
    release = anyio.Event()

    async def pair(name: str) -> None:
        async with registry.hold_together((LARGE, XLARGE)) as (small, large):
            assert (small.shape, large.shape) == (LARGE, XLARGE)
            assert registry.in_use() == 6, "the other pair holds nothing while it waits"
            order.append(name)
            await release.wait()

    async with anyio.create_task_group() as group:
        group.start_soon(pair, "first")
        await anyio.sleep(0.05)
        group.start_soon(pair, "second")
        await anyio.sleep(0.05)
        assert order == ["first"] and registry.in_use() == 6
        release.set()
    assert order == ["first", "second"] and registry.in_use() == 0


async def test_hosts_that_together_exceed_the_whole_budget_are_refused_at_once() -> None:
    registry = _registry(_Clock(), max_vcpus=4)
    with pytest.raises(AdmissionError, match="m7i.large, m7i.xlarge: 6 vCPUs.*whole budget"):
        async with registry.hold_together((LARGE, XLARGE)):
            raise AssertionError("never reached")
    assert registry.in_use() == 0


async def test_a_launch_refused_among_hosts_held_together_keeps_its_charge() -> None:
    """Otherwise the replacement would wait behind the queue while its holder holds the other
    host, and a reservation ahead of it that needs that host's vCPUs too would never be
    granted."""
    clock = _Clock()
    registry = _registry(clock, max_vcpus=6)
    admitted: list[str] = []

    async def waiter() -> None:
        async with registry.hold(XLARGE):
            admitted.append("waiter")

    async with anyio.create_task_group() as group:
        async with registry.hold_together((LARGE, XLARGE)) as (_, first):
            group.start_soon(waiter)
            await anyio.sleep(0.05)
            _launch(registry, first, clock)
            registry.refused(first)
            assert first.released_because == "refused"
            assert registry.in_use() == 6, "kept for the launch that replaces it"
            await anyio.sleep(0.05)
            assert admitted == []
            with anyio.fail_after(1):
                second = await registry.reserve(XLARGE, replacing=first)  # ahead of the waiter
            assert second is not first and registry.in_use() == 6
            _launch(registry, second, clock, n=2)
            registry.refused(second)
            assert registry.in_use() == 6
        # The block gave back what it kept; nothing replaced the second refusal.
        registry.detach(second)
    assert admitted == ["waiter"] and registry.in_use() == 0


async def test_a_refused_launch_of_a_host_held_alone_gives_its_charge_back() -> None:
    clock = _Clock()
    registry = _registry(clock, max_vcpus=4)
    async with registry.hold(XLARGE) as first:
        _launch(registry, first, clock)
        registry.refused(first)
        assert registry.in_use() == 0
        async with registry.hold(XLARGE):  # anyone may take it
            assert registry.in_use() == 4


async def test_reservations_are_spaced_by_the_launch_interval() -> None:
    registry = CapacityRegistry(64, min_launch_interval_s=0.2)
    granted: list[float] = []
    for _ in range(3):
        async with registry.hold(LARGE):
            granted.append(anyio.current_time())
    assert all(b - a >= 0.19 for a, b in zip(granted, granted[1:]))


async def test_a_reservation_only_unconfirmed_hosts_block_fails_naming_them() -> None:
    clock = _Clock()
    registry = _registry(clock, max_vcpus=4)
    async with registry.hold(XLARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.launched(allocation, "i-stuck")
    with pytest.raises(AdmissionError, match="i-stuck"):
        await registry.reserve(LARGE)


# --- reconciliation -------------------------------------------------------------------------------


async def test_a_detached_instance_is_released_once_ec2_reports_it_terminated() -> None:
    clock = _Clock()
    ec2 = _Ec2()
    registry = _registry(clock, ec2)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.launched(allocation, "i-1")
    ec2.states["i-1"] = "running"
    await registry.reconcile()
    assert ec2.checks == [], "not due until a recheck interval after detaching"
    clock.at += RECHECK_INTERVAL
    await registry.reconcile()
    assert registry.in_use() == 2, "still running"
    ec2.states["i-1"] = "terminated"
    await registry.reconcile()
    assert ec2.checks == ["i-1"], "rechecked only after another interval"
    clock.at += RECHECK_INTERVAL
    await registry.reconcile()
    assert registry.in_use() == 0


async def test_an_uncertain_launch_is_looked_up_only_after_the_backstops_had_their_time() -> None:
    """An empty listing soon after a launch proves nothing; one after `expires-at` and the
    janitor's slack does."""
    clock = _Clock()
    ec2 = _Ec2()
    registry = _registry(clock, ec2)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.uncertain(allocation)
    assert allocation.expires_at is not None
    clock.at = allocation.expires_at
    await registry.reconcile()
    assert ec2.checks == [] and registry.in_use() == 2
    clock.at = allocation.expires_at + RETENTION_SLACK
    await registry.reconcile()
    assert ec2.checks == ["lease-1-0"] and registry.in_use() == 2, "one empty listing isn't proof"
    clock.at += RECHECK_INTERVAL
    await registry.reconcile()
    assert registry.in_use() == 0, "two, a check interval apart, after the backstop are"


async def test_an_uncertain_launch_found_running_late_stays_charged_until_terminated() -> None:
    clock = _Clock()
    ec2 = _Ec2()
    registry = _registry(clock, ec2)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.uncertain(allocation)
    assert allocation.expires_at is not None
    ec2.tokens["lease-1-0"] = [("i-9", "running")]
    clock.at = allocation.expires_at + RETENTION_SLACK
    await registry.reconcile()
    assert allocation.instance_id == "i-9" and registry.in_use() == 2
    ec2.states["i-9"] = "terminated"
    clock.at += RECHECK_INTERVAL
    await registry.reconcile()
    assert registry.in_use() == 0


async def test_without_an_inspector_nothing_is_released_by_time_alone() -> None:
    clock = _Clock()
    registry = _registry(clock)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.uncertain(allocation)
    clock.at += timedelta(days=30)
    await registry.reconcile()
    assert registry.in_use() == 2


async def test_a_failed_check_keeps_the_charge_and_checks_again_later() -> None:
    clock = _Clock()
    ec2 = _Ec2()
    ec2.error = RuntimeError("throttled")
    registry = _registry(clock, ec2)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.launched(allocation, "i-1")
    clock.at += RECHECK_INTERVAL
    await registry.reconcile()
    assert registry.in_use() == 2
    assert allocation.next_check == clock() + RECHECK_INTERVAL


async def test_a_host_detached_during_a_check_is_not_lost() -> None:
    """A check awaiting EC2 must not overwrite records that changed or appeared meanwhile."""
    clock = _Clock()
    ec2 = _Ec2()
    registry = _registry(clock, ec2)
    async with registry.hold(LARGE) as first:
        _launch(registry, first, clock, 1)
        registry.launched(first, "i-1")
    ec2.states["i-1"] = "terminated"
    clock.at += RECHECK_INTERVAL
    ec2.gate = anyio.Event()
    second: Allocation | None = None
    async with anyio.create_task_group() as group:
        group.start_soon(registry.reconcile)
        await anyio.sleep(0.01)  # the check is waiting on EC2
        second = await registry.reserve(LARGE)
        _launch(registry, second, clock, 2)
        registry.launched(second, "i-2")
        registry.detach(second)
        ec2.gate.set()
    assert second is not None
    assert first.released and not second.released
    assert registry.in_use() == 2, "the second host is still charged"


@pytest.mark.parametrize("meanwhile", ["launched", "terminated"])
async def test_a_check_overtaken_by_a_newer_observation_doesnt_apply(meanwhile: str) -> None:
    """The check found nothing for the token, but the instance was reported meanwhile: the
    stale "nothing there" must not release it."""
    clock = _Clock()
    ec2 = _Ec2()
    registry = _registry(clock, ec2)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.uncertain(allocation)
    assert allocation.expires_at is not None
    clock.at = allocation.expires_at + RETENTION_SLACK
    ec2.token_gate = anyio.Event()
    async with anyio.create_task_group() as group:
        group.start_soon(registry.reconcile)
        await anyio.sleep(0.01)  # the token lookup is waiting on EC2
        registry.launched(allocation, "i-late")
        if meanwhile == "terminated":
            registry.terminated(allocation)
        ec2.token_gate.set()
    if meanwhile == "launched":
        assert registry.in_use() == 2, "its instance is known now and not confirmed terminated"
    else:
        assert allocation.released_because == "terminated"


async def test_overlapping_checks_check_each_record_once() -> None:
    clock = _Clock()
    ec2 = _Ec2()
    registry = _registry(clock, ec2)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.launched(allocation, "i-1")
    ec2.states["i-1"] = "terminated"
    clock.at += RECHECK_INTERVAL
    ec2.gate = anyio.Event()
    async with anyio.create_task_group() as group:
        group.start_soon(registry.reconcile)
        group.start_soon(registry.reconcile)
        await anyio.sleep(0.01)
        ec2.gate.set()
    assert ec2.checks == ["i-1"]
    assert registry.in_use() == 0


async def test_a_waiting_reservation_is_admitted_once_reconciliation_frees_capacity() -> None:
    clock = _Clock()
    ec2 = _Ec2()
    registry = _registry(clock, ec2, max_vcpus=4)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.launched(allocation, "i-1")
    ec2.states["i-1"] = "terminated"
    clock.at += RECHECK_INTERVAL
    with anyio.fail_after(1):
        async with registry.hold(XLARGE):
            assert registry.in_use() == 4


# --- release evidence -------------------------------------------------------------------------


async def test_an_instance_ec2_cant_find_stays_charged_before_the_expiry_backstop() -> None:
    """EC2 can be unaware of a recently launched instance by id; not finding it is no proof."""
    clock = _Clock()
    ec2 = _Ec2()  # knows no instance: every lookup comes back empty
    registry = _registry(clock, ec2)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.launched(allocation, "i-1")
    assert allocation.expires_at is not None
    for _ in range(5):
        clock.at += RECHECK_INTERVAL
        await registry.reconcile()
    assert clock() < allocation.expires_at + RETENTION_SLACK
    assert registry.in_use() == 2 and len(ec2.checks) == 5


async def test_after_the_backstop_repeated_absence_releases_and_a_sighting_resets_it() -> None:
    clock = _Clock()
    ec2 = _Ec2()
    registry = _registry(clock, ec2)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.launched(allocation, "i-1")
    assert allocation.expires_at is not None
    clock.at = allocation.expires_at + RETENTION_SLACK
    await registry.reconcile()  # absent once
    ec2.states["i-1"] = "shutting-down"
    clock.at += RECHECK_INTERVAL
    await registry.reconcile()  # seen: absences start over
    del ec2.states["i-1"]
    for _ in range(ABSENCES_TO_RELEASE - 1):
        clock.at += RECHECK_INTERVAL
        await registry.reconcile()
    assert registry.in_use() == 2
    clock.at += RECHECK_INTERVAL
    await registry.reconcile()
    assert registry.in_use() == 0


async def test_a_reported_termination_releases_at_once() -> None:
    clock = _Clock()
    ec2 = _Ec2()
    registry = _registry(clock, ec2)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.launched(allocation, "i-1")
    ec2.states["i-1"] = "terminated"
    clock.at += RECHECK_INTERVAL
    await registry.reconcile()
    assert registry.in_use() == 0


# --- waiting and bookkeeping ------------------------------------------------------------------


async def test_a_waiting_reservation_doesnt_spin_while_another_task_checks_ec2() -> None:
    clock = _Clock()
    ec2 = _Ec2()
    registry = _registry(clock, ec2, max_vcpus=6)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.launched(allocation, "i-1")
    # A running host (reserved before the detached one's check is due): the waiter needs the
    # detached one's vCPUs too.
    await registry.reserve(LARGE)
    ec2.states["i-1"] = "terminated"
    clock.at += RECHECK_INTERVAL
    ec2.gate = anyio.Event()
    reconciles = 0
    real_reconcile = registry.reconcile

    async def counting_reconcile() -> None:
        nonlocal reconciles
        reconciles += 1
        await real_reconcile()

    registry.reconcile = counting_reconcile  # type: ignore[method-assign]
    admitted = anyio.Event()

    async def waiter() -> None:
        async with registry.hold(XLARGE):
            admitted.set()

    async with anyio.create_task_group() as group:
        group.start_soon(registry.reconcile)  # the check that holds the record
        await anyio.sleep(0.01)
        group.start_soon(waiter)
        await anyio.sleep(0.2)
        assert reconciles < 5, f"{reconciles} reconciliations while one check was pending"
        assert not admitted.is_set()
        ec2.gate.set()  # the check finishes, and wakes the waiter
        with anyio.fail_after(1):
            await admitted.wait()


async def test_released_allocations_are_dropped_once_their_holder_is_gone() -> None:
    clock = _Clock()
    registry = _registry(clock)
    for n in range(50):
        async with registry.hold(LARGE) as allocation:
            _launch(registry, allocation, clock, n)
            registry.launched(allocation, f"i-{n}")
            registry.terminated(allocation)
            registry.terminated(allocation)  # harmless after release
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock, 99)
        registry.refused(allocation)
        assert registry.in_use() == 0
    assert registry.charged() == []
    assert registry._records == {}  # pyright: ignore[reportPrivateUsage]
    fresh = await registry.reserve(LARGE)
    assert fresh.id > allocation.id, "ids are never reused"


async def test_a_check_that_releases_nothing_still_wakes_waiters_to_replan() -> None:
    """While a record is being checked, waiters don't schedule a wake for it; once the check
    ends (here, the host still running), they must be woken to plan around its next check."""
    clock = _Clock()
    ec2 = _Ec2()
    registry = _registry(clock, ec2, max_vcpus=6)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.launched(allocation, "i-1")
    await registry.reserve(LARGE)
    ec2.states["i-1"] = "running"
    clock.at += RECHECK_INTERVAL
    ec2.gate = anyio.Event()
    reconciles = 0
    real_reconcile = registry.reconcile

    async def counting_reconcile() -> None:
        nonlocal reconciles
        reconciles += 1
        await real_reconcile()

    registry.reconcile = counting_reconcile  # type: ignore[method-assign]
    async with anyio.create_task_group() as group:
        group.start_soon(registry.reconcile)
        await anyio.sleep(0.01)
        group.start_soon(registry.reserve, XLARGE)
        await anyio.sleep(0.05)
        before = reconciles
        ec2.gate.set()
        await anyio.sleep(0.05)
        assert reconciles > before, "the waiter was woken when the check ended"
        group.cancel_scope.cancel()


async def test_an_allocation_released_by_reconciliation_is_dropped_too() -> None:
    clock = _Clock()
    ec2 = _Ec2()
    registry = _registry(clock, ec2)
    async with registry.hold(LARGE) as allocation:
        _launch(registry, allocation, clock)
        registry.launched(allocation, "i-1")
    ec2.states["i-1"] = "terminated"
    clock.at += RECHECK_INTERVAL
    await registry.reconcile()
    assert allocation.released
    assert registry._records == {}  # pyright: ignore[reportPrivateUsage]


async def test_a_registry_rejects_an_allocation_it_did_not_grant() -> None:
    """Passing one registry's allocation to another must never touch the other's records, even
    when the numeric ids coincide."""
    clock = _Clock()
    mine, theirs = _registry(clock), _registry(clock)
    async with mine.hold(LARGE) as foreign:
        _launch(mine, foreign, clock)
        mine.launched(foreign, "i-a")
    held = await theirs.reserve(LARGE)  # the same id as `foreign`
    _launch(theirs, held, clock)
    theirs.launched(held, "i-b")
    assert held.id == foreign.id
    for observe in (theirs.terminated, theirs.detach, theirs.sending, theirs.refused):
        with pytest.raises(ValueError, match="isn't this registry's"):
            observe(foreign)
    impostor = Allocation(id=held.id, shape=LARGE, registry=theirs, released_because="refused")
    with pytest.raises(ValueError, match="isn't this registry's"):
        theirs.detach(impostor)
    assert theirs.in_use() == 2 and held in theirs.charged()
