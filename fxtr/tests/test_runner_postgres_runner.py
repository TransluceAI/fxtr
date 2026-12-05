"""The job runner in isolation over a real database: seeding and pushing work, starting each item
once, settling, the lease (an eviction and a cancel from elsewhere), interrupting, the step
limiter, reconciliation taking over a step whose owner went stale, and the array queries a job
runs — on the engine, and again on a second attempt and in a later job."""

from __future__ import annotations

import contextvars
import dataclasses
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, cast

import anyio
import pytest
from postgres_testing import (
    FAST,
    a_code_version,
    a_job,
    a_runner,
    active,
    age_heartbeat,
    behind,
    entity_queries,
    queried_cids,
    request,
    runner_task,
    running_root,
    set_attempt_state,
    start_root,
    start_step,
    wait_until,
)
from sqlalchemy import select

import fxtr
from fxtr.core import codec
from fxtr.core.entities import BoundID
from fxtr.core.entity_data import EntityID
from fxtr.duckdb_engine import local_query
from fxtr.entity_defns.array import Array, ArrayType
from fxtr.entity_defns.dataclass_entity import DataclassEntity
from fxtr.entity_defns.query import count, value
from fxtr.entity_defns.query_plan import QueryPlan
from fxtr.entity_defns.schema import IdSchema, optional, struct_of
from fxtr.experiment.handles import ArrayHandle
from fxtr.experiment.registry import FunctionRegistry
from fxtr.experiment.steps import StepContext, step
from fxtr.experiment.workflows import WorkflowContext, workflow
from fxtr.runner import nodes
from fxtr.runner.driver import in_process_executor
from fxtr.runner.steps import StepRequest

pytest.importorskip("sqlalchemy")

from fxtr.runner.postgres import execution, ledger  # noqa: E402
from fxtr.runner.postgres import runner as runner_module  # noqa: E402
from fxtr.runner.postgres.database import Database, Transaction  # noqa: E402
from fxtr.runner.postgres.entities import PostgresEntityStorage  # noqa: E402
from fxtr.runner.postgres.evaluator import Evaluator  # noqa: E402
from fxtr.runner.postgres.execution import (  # noqa: E402
    AttemptRecord,
    StartInvocation,
)
from fxtr.runner.postgres.jobs import Jobs  # noqa: E402
from fxtr.runner.postgres.ledger import InvocationRecord, JobID  # noqa: E402
from fxtr.runner.postgres.runner import (  # noqa: E402
    UNREADABLE_REQUEST,
    JobEvictedError,
    JobRunner,
    RunLimits,
    RunnerSettings,
    run_job,
)
from fxtr.runner.postgres.schema import attempts  # noqa: E402
from fxtr.runner.postgres.shared_inputs_of_mapped_steps import (
    SharedInputsOfMappedSteps,  # noqa: E402
)

pytestmark = pytest.mark.anyio

IDS_TYPE = ArrayType.of(("[id: int]", int))
IDS = Array.from_items([((1,), 10), ((2,), 20)], IDS_TYPE)
OTHER_IDS = Array.from_items([((1,), 30), ((2,), 40)], IDS_TYPE)

# Knobs the test bodies read: a gate that holds a body or a step open, and counters.
GATE: anyio.Event | None = None
BODY_CALLS = [0]
STEP_CALLS = [0]
STEPS_RUNNING = [0]
STEPS_AT_ONCE = [0]


@pytest.fixture(autouse=True)
def reset_knobs() -> None:
    global GATE
    GATE = None
    BODY_CALLS[0] = 0
    STEP_CALLS[0] = 0
    STEPS_RUNNING[0] = 0
    STEPS_AT_ONCE[0] = 0


async def gate_open() -> None:
    if GATE is not None:
        await GATE.wait()


# ---- the functions the tests run ----


@workflow(inputs={"x": int}, output=int)
async def echo(context: WorkflowContext, x: ArrayHandle[int]) -> ArrayHandle[int]:
    BODY_CALLS[0] += 1
    return x


@workflow(inputs={"x": int}, output=int)
async def gated(context: WorkflowContext, x: ArrayHandle[int]) -> ArrayHandle[int]:
    BODY_CALLS[0] += 1
    await x.observe()
    await gate_open()
    return x


@workflow(inputs={"x": int}, output=("[copy: str]", int))
async def child(context: WorkflowContext, x: ArrayHandle[int]) -> ArrayHandle[int]:
    return context.stack({"a": x, "b": x}, dim="copy")


@workflow(inputs={"ids": IDS_TYPE}, output=("[id: int, copy: str]", int))
async def parent(context: WorkflowContext, ids: ArrayHandle[int]) -> ArrayHandle[int]:
    return context.run_child_workflow("child", child, {"x": ids}, map_over=["id"])


@step(inputs={"x": int}, output=int)
async def double(context: StepContext, x: int) -> int:
    STEP_CALLS[0] += 1
    STEPS_RUNNING[0] += 1
    STEPS_AT_ONCE[0] = max(STEPS_AT_ONCE[0], STEPS_RUNNING[0])
    try:
        await anyio.sleep(0.05)  # long enough for a second step to overlap, if one may
        await gate_open()
        return 2 * x
    finally:
        STEPS_RUNNING[0] -= 1


@workflow(inputs={"x": int}, output=int)
async def double_once(context: WorkflowContext, x: ArrayHandle[int]) -> ArrayHandle[int]:
    return context.run_step("double", double, {"x": x})


@workflow(inputs={"ids": IDS_TYPE}, output=IDS_TYPE)
async def double_each(context: WorkflowContext, ids: ArrayHandle[int]) -> ArrayHandle[int]:
    return context.run_step("double", double, {"x": ids}, map_over=["id"])


@step(inputs={"values": IDS_TYPE}, output=int)
async def add_up(context: StepContext, values: Array[int]) -> int:
    STEP_CALLS[0] += 1
    return sum(int(cast("int", each)) for each in values.raw_values())


@step(inputs={"x": int}, output=int)
async def refuse(context: StepContext, x: int) -> int:
    raise ValueError("refused")


@workflow(inputs={"ids": IDS_TYPE}, output=int)
async def double_each_then_add_up_then_double(
    context: WorkflowContext, ids: ArrayHandle[int]
) -> ArrayHandle[int]:
    """A mapped step, then a step over all of its results, then a step over that one's output."""
    doubled = context.run_step("double", double, {"x": ids}, map_over=["id"])
    total = context.run_step("total", add_up, {"values": doubled})
    return context.run_step("again", double, {"x": total})


@workflow(inputs={"x": int}, output=int)
async def refuse_then_double(context: WorkflowContext, x: ArrayHandle[int]) -> ArrayHandle[int]:
    """A step that fails, then a step that takes the failed step's output."""
    refused = context.run_step("refuse", refuse, {"x": x})
    return context.run_step("double", double, {"x": refused})


@step(inputs={"x": int, "y": int}, output=int)
async def add(context: StepContext, x: int, y: int) -> int:
    STEP_CALLS[0] += 1
    return x + y


@workflow(inputs={"a": IDS_TYPE, "b": IDS_TYPE}, output=IDS_TYPE)
async def add_each_then_filter(
    context: WorkflowContext, a: ArrayHandle[int], b: ArrayHandle[int]
) -> ArrayHandle[int]:
    """A mapped step, then a second one whose two inputs must have the same keys, then a query
    over the second step's output. The second step is ready to expand only when the first step
    has finished, which is after the body has returned."""
    doubled = context.run_step("double", double, {"x": a}, map_over=["id"])
    added = context.run_step("add", add, {"x": doubled, "y": b}, map_over=["id"])
    return added.query().filter(value() >= 0).collect()


OTHER_KEYS = Array.from_items([((7,), 30), ((8,), 40)], IDS_TYPE)
"""An array whose keys are not those of ``IDS``, so that a step mapped over both with an exact
join cannot be expanded."""


SLOW_FALLBACK = RunnerSettings(reconcile_interval=60, poll_interval=60)
"""Settings whose fallback intervals are longer than a test may take: a pass that only a fallback
interval would start makes the test time out."""


# ---- helpers ----


def jobs(database: Database) -> Jobs:
    return Jobs(database, PostgresEntityStorage(database))


async def run(database: Database, job: JobID, registry: FunctionRegistry, **kwargs: Any) -> Any:
    """``run_job`` at the fixture code version."""
    code_version = await a_code_version(database)
    return await run_job(database, job, registry, code_version=code_version, **kwargs)


async def root_of(database: Database, job_id: JobID) -> InvocationRecord:
    async with database.transaction() as tx:
        return await ledger.find_invocation(tx, job_id, "root")


async def attempts_of(database: Database, job_id: JobID) -> list[AttemptRecord]:
    """The attempts of the job's root invocation, oldest first."""
    root = await root_of(database, job_id)
    async with database.transaction() as tx:
        return await execution.list_attempts(tx, root.id)


async def step_attempts(database: Database) -> list[AttemptRecord]:
    """The attempt behind every cache entry: its current one, or the one that produced the step
    result it offers (the step result's id)."""
    async with database.transaction() as tx:
        entries = await execution.list_cache_entries(tx)
        return [await execution.get_attempt(tx, behind(entry)) for entry in entries]


async def explain(database: Database, job_id: JobID) -> str:
    """Every invocation's attempts with their states, errors and reasons: what to read when a
    job did not end the way a test expected."""
    described = await jobs(database).describe(job_id)
    return repr(
        {
            path: [(a.attempt.state, a.attempt.error, a.attempt.reason) for a in inv.attempts]
            for path, inv in described.invocations.items()
        }
    )


async def wait_until_running(database: Database, job_id: JobID) -> None:
    async def running() -> bool:
        return any(a.live for a in await attempts_of(database, job_id))

    await wait_until(running)


async def in_the_body() -> bool:
    return BODY_CALLS[0] == 1


async def wait_until_a_step_runs(database: Database) -> None:
    async def running() -> bool:
        return any(a.live for a in await step_attempts(database))

    await wait_until(running)


# ---- seeding, pushing, and settling ----


async def test_a_runner_seeds_its_queue_from_pending_work_and_settles_succeeded(
    database: Database,
) -> None:
    job = await jobs(database).create(echo, {"x": Array.scalar(2, int)})
    settled = await run(database, job, FunctionRegistry([echo]), settings=FAST)
    assert settled.state == "succeeded"
    assert await jobs(database).result(job) == Array.scalar(2, int)


STAGGERED_IDS = Array.from_items([((i,), i) for i in range(1, 7)], IDS_TYPE)


@step(inputs={"x": int}, output=int)
async def staggered(context: StepContext, x: int) -> int:
    await anyio.sleep(0.03 * x)  # the steps finish one after another
    return x


@workflow(inputs={"ids": IDS_TYPE}, output=IDS_TYPE)
async def staggered_each(context: WorkflowContext, ids: ArrayHandle[int]) -> ArrayHandle[int]:
    return context.run_step("staggered", staggered, {"x": ids}, map_over=["id"])


async def test_collection_does_not_judge_a_target_again_once_done(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once a pass finds a step done, later passes leave it out of the keys they judge: a pass
    costs what is outstanding, so a node of many steps does not re-judge its finished ones on
    every wake."""
    job = await jobs(database).create(staggered_each, {"ids": STAGGERED_IDS})
    runner = await a_runner(
        database, job, staggered_each, staggered, limits=RunLimits(steps=len(STAGGERED_IDS))
    )
    step_statuses = execution.step_statuses
    done: set[str] = set()
    judged_again: set[str] = set()
    passes_after_a_done_step = 0

    async def watched(tx: Any, job_id: JobID, cache_keys: Any) -> dict[str, Any]:
        nonlocal passes_after_a_done_step
        keys = set(cache_keys)
        judged_again.update(keys & done)
        passes_after_a_done_step += bool(done)
        statuses = await step_statuses(tx, job_id, keys)
        # A step this job ran is on offer (Ready) when first seen finished, and the pass binds it
        # at once; nothing clears a key here, so either way it is done from then on.
        done.update(
            key
            for key, status in statuses.items()
            if isinstance(status, execution.Done | execution.Ready)
        )
        return statuses

    monkeypatch.setattr(execution, "step_statuses", watched)
    assert (await runner.run()).state == "succeeded"
    assert await jobs(database).result(job) == STAGGERED_IDS
    assert len(done) == len(STAGGERED_IDS) and passes_after_a_done_step > 0
    assert judged_again == set()


async def test_judging_stays_proportional_to_a_mapped_child_workflows_children(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parent of many children, each waiting on a step of its own: every attempt is woken for
    its own targets and judges only what changed, so the whole job judges each target a bounded
    number of times. An attempt woken by its siblings, or judging everything outstanding on every
    wake, would judge on the order of the square of the children. The fallback intervals are set
    out of reach, so the targets' wakes alone carry the job."""
    count = 16
    ids = Array.from_items([((i,), i) for i in range(count)], IDS_TYPE)

    @workflow(name="test.double_in_each_child", inputs={"ids": IDS_TYPE}, output=IDS_TYPE)
    async def double_in_each_child(
        context: WorkflowContext, ids: ArrayHandle[int]
    ) -> ArrayHandle[int]:
        return context.run_child_workflow("child", double_once, {"x": ids}, map_over=["id"])

    job = await jobs(database).create(double_in_each_child, {"ids": ids})
    runner = await a_runner(
        database,
        job,
        double_in_each_child,
        double_once,
        double,
        settings=RunnerSettings(reconcile_interval=60, poll_interval=60),
    )
    step_statuses, statuses = execution.step_statuses, execution.statuses
    steps_judged = children_judged = 0

    async def counted_steps(tx: Any, job_id: JobID, cache_keys: Any) -> dict[str, Any]:
        nonlocal steps_judged
        keys = set(cache_keys)
        steps_judged += len(keys)
        return await step_statuses(tx, job_id, keys)

    async def counted_children(tx: Any, job_id: JobID, invocations: Any) -> dict[Any, Any]:
        nonlocal children_judged
        children = list(invocations)
        children_judged += len(children)
        return await statuses(tx, job_id, children)

    monkeypatch.setattr(execution, "step_statuses", counted_steps)
    monkeypatch.setattr(execution, "statuses", counted_children)
    assert (await runner.run()).state == "succeeded"
    assert await jobs(database).result(job) == Array.from_items(
        [((i,), 2 * i) for i in range(count)], IDS_TYPE
    )
    # Each step is judged when it ends, and each child when it ends; a wake that lands while a
    # pass is under way can make for one more look.
    assert count <= steps_judged <= 2 * count
    assert count <= children_judged <= 2 * count


async def test_a_runner_holds_an_item_until_its_task_ends_and_then_wakes_its_topic(
    database: Database,
) -> None:
    global GATE
    GATE = anyio.Event()
    job = await jobs(database).create(double_once, {"x": Array.scalar(2, int)})
    runner = await a_runner(database, job, double_once, double)
    listener = database.subscribe()
    async with runner_task(runner) as outcome:
        await wait_until_a_step_runs(database)
        (attempt,) = await step_attempts(database)
        assert attempt.cache_key is not None
        item = execution.StartStep(attempt.cache_key)
        assert runner.holds(item) and not runner.holds(execution.StartStep("elsewhere"))
        # Nothing was started for an item whose step is running already; its topic is woken all
        # the same once the runner no longer holds it, for whoever counted on the runner.
        listener.add(execution.step_topic("elsewhere"))
        runner.enqueue(execution.StartStep("elsewhere"))
        assert runner.holds(execution.StartStep("elsewhere"))
        assert await listener.wait(anyio.Event(), 5) == {execution.step_topic("elsewhere")}
        assert not runner.holds(execution.StartStep("elsewhere"))
        listener.add(execution.step_topic(attempt.cache_key))
        GATE.set()
    assert outcome.settled is not None and outcome.settled.state == "succeeded"
    assert not runner.holds(item)
    assert await listener.wait(anyio.Event(), 5) == {execution.step_topic(attempt.cache_key)}
    listener.close()


async def test_a_chain_of_steps_after_a_mapped_step_starts_without_a_fallback_pass(
    database: Database,
) -> None:
    """Each step of a chain starts in the pass that collects the step before it. No wake follows
    a collection, so a step left for the next pass would wait for the fallback interval."""
    job = await jobs(database).create(double_each_then_add_up_then_double, {"ids": IDS})
    registry = FunctionRegistry([double_each_then_add_up_then_double, double, add_up])
    with anyio.fail_after(10):
        settled = await run(database, job, registry, settings=SLOW_FALLBACK)
    assert settled.state == "succeeded", await explain(database, job)
    assert STEP_CALLS[0] == len(IDS) + 2  # the two mapped calls, the total, and the last double


async def test_a_step_that_takes_a_failed_steps_output_stops_the_job_without_a_fallback_pass(
    database: Database,
) -> None:
    """A step that fails gives its run node an error in the collection, and the step that takes
    its output takes the error. The attempt ends in the same pass, not at the fallback interval."""
    job = await jobs(database).create(refuse_then_double, {"x": Array.scalar(3, int)})
    registry = FunctionRegistry([refuse_then_double, refuse, double])
    with anyio.fail_after(10):
        settled = await run(database, job, registry, settings=SLOW_FALLBACK)
    assert settled.state == "stopped", await explain(database, job)
    assert STEP_CALLS[0] == 0  # the second step never ran


def passes_with_a_failed_expansion(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Watch the evaluator for the passes in which an expansion fails.

    A job usually gets one more wake soon after such a pass, by chance, and that wake hides a
    pass that left work undone. So a test asks about the pass itself, not about the time.

    Returns:
        A list that gets one item for each pass in which an expansion failed: whether the
        attempt had ended when that pass returned.
    """
    ended_in_the_same_pass: list[bool] = []
    step_of, fail_node = Evaluator.step, Evaluator._fail_node  # pyright: ignore[reportPrivateUsage]
    failed = [False]

    def failing(self: Evaluator, identity: Any, exc: Exception) -> None:
        failed[0] = True
        fail_node(self, identity, exc)

    async def watched(self: Evaluator) -> None:
        failed[0] = False
        await step_of(self)
        if failed[0]:
            ended_in_the_same_pass.append(self._attempt.ended)  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(Evaluator, "_fail_node", failing)
    monkeypatch.setattr(Evaluator, "step", watched)
    return ended_in_the_same_pass


async def test_a_query_over_a_step_that_cannot_be_expanded_fails_without_a_fallback_pass(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The expansion of a step fails in the pass that collects the step before it, and gives
    the step's run node an error. The query node that reads the step's output takes the error
    in the same pass. No wake follows a failed expansion, so a node left for the next pass would
    wait for the fallback interval."""
    ended_in_the_same_pass = passes_with_a_failed_expansion(monkeypatch)
    job = await jobs(database).create(add_each_then_filter, {"a": IDS, "b": OTHER_KEYS})
    registry = FunctionRegistry([add_each_then_filter, double, add])
    with anyio.fail_after(10):
        settled = await run(database, job, registry, settings=SLOW_FALLBACK)
    assert settled.state == "stopped", await explain(database, job)
    assert ended_in_the_same_pass == [True]
    assert STEP_CALLS[0] == len(IDS)  # the first step's calls ran, and no call of ``add``


async def test_step_completions_progress_without_reconciling_a_live_workflow(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Steps ending while their workflow is live trigger no settle: the evaluator's pushes carry the
    job forward, and the runner settles only in its first pass (the seed) and once the root's
    ending leaves nothing live. Each settle reads the whole job while holding the job attempt's
    row."""
    collected = anyio.Event()
    release = anyio.Event()

    @workflow(name="test.gated_collection", inputs={"ids": IDS_TYPE}, output=IDS_TYPE)
    async def gated_collection(context: WorkflowContext, ids: ArrayHandle[int]) -> ArrayHandle[int]:
        result = context.run_step("double", double, {"x": ids}, map_over=["id"])
        await result.observe()
        collected.set()
        await release.wait()
        return result

    job = await jobs(database).create(gated_collection, {"ids": IDS})
    runner = await a_runner(
        database, job, gated_collection, double, settings=RunnerSettings(reconcile_interval=60)
    )
    settle = execution.settle
    passes = 0

    async def counted(tx: Any, job_id: JobID) -> execution.Settlement:
        nonlocal passes
        passes += 1
        return await settle(tx, job_id)

    monkeypatch.setattr(execution, "settle", counted)
    async with runner_task(runner) as outcome:
        await collected.wait()
        # The steps have all ended while the workflow is live: none of their endings settled.
        await anyio.sleep(0.05)
        assert passes == 1  # the seed
        release.set()
    assert outcome.error is None
    assert outcome.settled is not None and outcome.settled.state == "succeeded"
    assert passes == 2  # the root's ending left nothing live


async def test_periodic_reconciliation_recovers_dropped_pushes_with_a_live_parent(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step whose push never reached the queue still runs while its workflow is live: the
    reconciliation interval re-derives what is due, without waiting for the runner to be idle."""
    job = await jobs(database).create(double_each, {"ids": IDS})
    runner = await a_runner(database, job, double_each, double, settings=FAST)
    reconcile = runner._reconcile
    enqueue = runner.enqueue
    # Set only in the scheduling task, for the length of a pass: item tasks keep pushing while a
    # pass waits on the database, and those pushes must still be dropped.
    reconciling = contextvars.ContextVar("reconciling", default=False)
    dropped = 0

    async def counted() -> execution.JobAttemptRecord | None:
        token = reconciling.set(True)
        try:
            return await reconcile()
        finally:
            reconciling.reset(token)

    def drop_push(item: execution.WorkItem) -> None:
        nonlocal dropped
        if isinstance(item, execution.StartStep) and not reconciling.get():
            dropped += 1
            return
        enqueue(item)

    monkeypatch.setattr(runner, "_reconcile", counted)
    monkeypatch.setattr(runner, "enqueue", drop_push)
    assert (await runner.run()).state == "succeeded"
    assert dropped > 0
    assert STEP_CALLS[0] == len(IDS)


async def test_no_timed_reconciliation_runs_while_steps_wait_for_a_slot(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner starts no timed reconcile pass while a step waits for a slot. A waiting step
    proves that the queue has work, and no step can start or finish while a pass reads the job
    (see ``JobRunner._timed_reconcile_due``)."""
    global GATE
    GATE = anyio.Event()  # holds the one running step open, so the other steps keep waiting
    job = await jobs(database).create(double_each, {"ids": STAGGERED_IDS})
    runner = await a_runner(
        database, job, double_each, double, settings=FAST, limits=RunLimits(steps=1)
    )
    reconcile = runner._reconcile
    passes = 0

    async def counted() -> execution.JobAttemptRecord | None:
        nonlocal passes
        passes += 1
        return await reconcile()

    monkeypatch.setattr(runner, "_reconcile", counted)
    async with runner_task(runner) as outcome:
        await wait_until_a_step_runs(database)
        before = passes
        await anyio.sleep(5 * FAST.reconcile_interval)
        while_waiting = passes - before
        GATE.set()
    assert while_waiting == 0
    assert outcome.settled is not None and outcome.settled.state == "succeeded"
    assert STEP_CALLS[0] == len(STAGGERED_IDS)


async def test_a_dropped_push_is_recovered_once_no_step_waits_for_a_slot(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner still runs a step that never reached the queue, although the runner skipped
    its timed reconcile passes while other steps waited for a slot. The timed passes resume
    when no step waits, and the next pass queues the missing step."""
    job = await jobs(database).create(double_each, {"ids": STAGGERED_IDS})
    runner = await a_runner(
        database, job, double_each, double, settings=FAST, limits=RunLimits(steps=1)
    )
    reconcile = runner._reconcile
    enqueue = runner.enqueue
    # True only in the scheduling task, and only while a reconcile pass runs.
    reconciling = contextvars.ContextVar("reconciling", default=False)
    dropped: list[execution.WorkItem] = []

    async def counted() -> execution.JobAttemptRecord | None:
        token = reconciling.set(True)
        try:
            return await reconcile()
        finally:
            reconciling.reset(token)

    def drop_one(item: execution.WorkItem) -> None:
        if isinstance(item, execution.StartStep) and not reconciling.get():
            if not dropped:
                dropped.append(item)
            if item == dropped[0]:
                return  # only a reconcile pass may queue the dropped step
        enqueue(item)

    monkeypatch.setattr(runner, "_reconcile", counted)
    monkeypatch.setattr(runner, "enqueue", drop_one)
    with anyio.fail_after(10):
        assert (await runner.run()).state == "succeeded"
    assert dropped
    assert STEP_CALLS[0] == len(STAGGERED_IDS)


async def test_two_pushes_for_one_invocation_start_one_attempt(database: Database) -> None:
    job = await jobs(database).create(echo, {"x": Array.scalar(2, int)})
    runner = await a_runner(database, job, echo)
    root = await root_of(database, job)
    runner.enqueue(StartInvocation(root.id))
    runner.enqueue(StartInvocation(root.id))  # the same item, and the seed names it as well
    settled = await runner.run()
    assert settled.state == "succeeded"
    assert BODY_CALLS[0] == 1
    assert [a.state for a in await attempts_of(database, job)] == ["completed"]


async def test_the_children_an_expansion_creates_are_pushed_and_run(database: Database) -> None:
    job = await jobs(database).create(parent, {"ids": IDS})
    settled = await run(database, job, FunctionRegistry([parent, child]), settings=FAST)
    assert settled.state == "succeeded", await explain(database, job)
    status = await jobs(database).status(job)
    assert {path: s.state for path, s in status.invocations.items()} == {
        "root": "completed",
        "root/child[id:1]": "completed",
        "root/child[id:2]": "completed",
    }


async def test_a_runner_that_starts_nothing_still_settles_stopped(database: Database) -> None:
    # The root was tried once under this job attempt and failed, staged without the close hook, so
    # nothing is due, nothing runs, and no attempt will close: only the runner's own settle can
    # end the episode.
    job = await a_job(database)
    started = await start_root(database, job)
    await set_attempt_state(database, started.attempt_id, "failed")
    job_attempt = await active(database, job)
    runner = JobRunner(
        database, job_attempt, execute=in_process_executor(FunctionRegistry()), settings=FAST
    )
    assert (await runner.run()).state == "stopped"


async def test_a_job_whose_only_work_failed_settles_stopped(database: Database) -> None:
    job = await jobs(database).create(echo, {"x": Array.scalar(2, int)})
    settled = await run(database, job, FunctionRegistry(), settings=FAST)  # no such workflow
    assert settled.state == "stopped"
    assert [a.state for a in await attempts_of(database, job)] == ["failed"]


# ---- the running row is covered from the moment it exists ----


async def test_a_workflow_task_cancelled_while_its_body_runs_still_abandons_the_row(
    database: Database,
) -> None:
    """The attempt object is built before the first await, so the ``finally`` that abandons the
    row covers the whole body. A cancellation anywhere in it leaves the row abandoned, not
    running."""
    global GATE
    GATE = anyio.Event()  # never opened: the body blocks until the task is cancelled
    job = await jobs(database).create(gated, {"x": Array.scalar(2, int)})
    runner = await a_runner(database, job, gated)
    async with runner_task(runner) as outcome:
        await wait_until_running(database, job)  # the row exists
        await wait_until(in_the_body)  # and the task is inside it, held at the gate
        outcome.kill()
    assert outcome.settled is None  # cancelled from outside, so it returned nothing
    assert [a.state for a in await attempts_of(database, job)] == ["abandoned"]
    async with database.transaction() as tx:
        (job_attempt,) = await execution.list_job_attempts(tx, job)
    assert job_attempt.state == "cancelled"


async def test_a_step_task_cancelled_while_loading_its_request_still_abandons_the_row(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = anyio.Event()
    original = PostgresEntityStorage.load

    async def slow_load(self: PostgresEntityStorage, ref: Any, **kwargs: Any) -> Any:
        loader = getattr(ref, "loader", None)
        if loader is not None and loader.static_type_id == StepRequest.fxtr_type_id():
            await gate.wait()  # the step attempt's request load, never released
        return await original(self, ref, **kwargs)

    monkeypatch.setattr(PostgresEntityStorage, "load", slow_load)
    job = await jobs(database).create(double_once, {"x": Array.scalar(2, int)})
    runner = await a_runner(database, job, double_once, double)
    async with runner_task(runner) as outcome:
        await wait_until_a_step_runs(database)  # the step's row exists; its task is in the load
        outcome.kill()
    assert outcome.settled is None  # cancelled from outside, so it returned nothing
    assert [a.state for a in await step_attempts(database)] == ["abandoned"]
    assert STEP_CALLS[0] == 0  # the step never ran


# ---- the lease ----


async def test_the_heartbeat_notices_an_eviction_and_the_runner_stops(database: Database) -> None:
    global GATE
    GATE = anyio.Event()
    job = await jobs(database).create(gated, {"x": Array.scalar(2, int)})
    runner = await a_runner(database, job, gated)
    async with runner_task(runner) as outcome:
        await wait_until_running(database, job)
        async with database.transaction() as tx:
            job_attempt = await execution.get_job_attempt(tx, runner.job_attempt.id)
            await execution.evict(tx, job_attempt, "taken over")
    assert isinstance(outcome.error, JobEvictedError)
    async with database.transaction() as tx:
        job_attempt = await execution.get_job_attempt(tx, runner.job_attempt.id)
    assert job_attempt.evicted and job_attempt.state == "stopped"  # the evictor settled it
    assert [a.state for a in await attempts_of(database, job)] == ["abandoned"]


async def test_a_cancel_from_elsewhere_drains_and_lets_a_running_step_finish(
    database: Database,
) -> None:
    global GATE
    GATE = anyio.Event()
    job = await jobs(database).create(double_once, {"x": Array.scalar(2, int)})
    runner = await a_runner(database, job, double_once, double)
    async with runner_task(runner) as outcome:
        await wait_until_a_step_runs(database)
        await jobs(database).cancel(job)
        await anyio.sleep(0.2)  # several heartbeats: the runner knows, the step runs on
        assert [a.state for a in await step_attempts(database)] == ["running"]
        GATE.set()
    assert outcome.settled is not None and outcome.settled.state == "cancelled"
    assert [a.state for a in await step_attempts(database)] == ["completed"]
    # The drained step's result is on offer at the key; nothing of the cancelled job ran to take
    # it, so the job binds to it when it is next run, without running the step again.
    async with database.transaction() as tx:
        entry = (await execution.list_cache_entries(tx))[0]
        assert await ledger.get_step_binding(tx, job, entry.cache_key) is None
        assert isinstance(await execution.step_status(tx, job, entry.cache_key), execution.Ready)
    settled = await (await a_runner(database, job, double_once, double)).run()
    assert settled.state == "succeeded" and STEP_CALLS[0] == 1
    async with database.transaction() as tx:
        assert await ledger.get_step_binding(tx, job, entry.cache_key) is not None


async def test_a_cancel_from_another_process_interrupts_what_waits_at_the_next_heartbeat(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel committed in another process wakes nothing here. The heartbeat that learns of it
    wakes the job attempt's topic, so a workflow waiting on a step is interrupted then, without
    waiting out a fallback interval (set out of reach here)."""
    global GATE
    GATE = anyio.Event()
    job = await jobs(database).create(double_once, {"x": Array.scalar(2, int)})
    runner = await a_runner(
        database,
        job,
        double_once,
        double,
        settings=RunnerSettings(heartbeat_interval=0.05, reconcile_interval=60, poll_interval=60),
    )
    async with runner_task(runner) as outcome:
        await wait_until_a_step_runs(database)
        # As another process would: the commit's own wakes never reach this one.
        with monkeypatch.context() as patched:
            patched.setattr(Transaction, "wake", lambda self, topic: None)
            await jobs(database).cancel(job)

        async def interrupted() -> bool:
            return [a.state for a in await attempts_of(database, job)] == ["interrupted"]

        await wait_until(interrupted)
        assert [a.state for a in await step_attempts(database)] == ["running"]
        GATE.set()
    assert outcome.settled is not None and outcome.settled.state == "cancelled"


# ---- interrupting ----


async def test_an_interrupt_settles_cancelled_and_lets_a_running_step_finish(
    database: Database,
) -> None:
    global GATE
    GATE = anyio.Event()
    job = await jobs(database).create(double_once, {"x": Array.scalar(2, int)})
    runner = await a_runner(database, job, double_once, double)
    async with runner_task(runner) as outcome:
        await wait_until_a_step_runs(database)
        runner.interrupt()
        await anyio.sleep(0.2)
        assert [a.state for a in await step_attempts(database)] == ["running"]
        GATE.set()
    assert outcome.settled is not None and outcome.settled.state == "cancelled"
    assert [a.state for a in await step_attempts(database)] == ["completed"]


async def test_a_second_interrupt_abandons_what_is_still_running(database: Database) -> None:
    global GATE
    GATE = anyio.Event()  # never opened: the step only ends by being stopped
    job = await jobs(database).create(double_once, {"x": Array.scalar(2, int)})
    runner = await a_runner(database, job, double_once, double)
    async with runner_task(runner) as outcome:
        await wait_until_a_step_runs(database)
        runner.interrupt()
        await anyio.sleep(0.1)
        runner.interrupt()
    assert outcome.settled is not None and outcome.settled.state == "cancelled"
    assert [a.state for a in await step_attempts(database)] == ["abandoned"]
    # The body stopped too: interrupted, if it noticed that nothing of the job is pending any more
    # before the second interrupt reached it, and abandoned otherwise.
    (root_attempt,) = await attempts_of(database, job)
    assert root_attempt.state in ("interrupted", "abandoned")


# ---- limits ----


async def test_the_step_limiter_bounds_concurrent_steps(database: Database) -> None:
    one = await jobs(database).create(double_each, {"ids": IDS})
    settled = await run(
        database,
        one,
        FunctionRegistry([double_each, double]),
        settings=FAST,
        limits=RunLimits(steps=1),
    )
    assert settled.state == "succeeded"
    assert STEP_CALLS[0] == 2 and STEPS_AT_ONCE[0] == 1
    # The same workflow again with room for both. Its root has another pathname, so its steps get
    # other cache keys and run rather than replay.
    STEPS_AT_ONCE[0] = 0
    two = await jobs(database).create(double_each, {"ids": OTHER_IDS}, root="again")
    settled = await run(
        database,
        two,
        FunctionRegistry([double_each, double]),
        settings=FAST,
        limits=RunLimits(steps=2),
    )
    assert settled.state == "succeeded"
    assert STEP_CALLS[0] == 4 and STEPS_AT_ONCE[0] == 2


# ---- reconciliation ----


async def test_a_step_held_by_an_evicted_job_attempt_is_taken_over(
    database: Database,
) -> None:
    inputs = {"x": Array.scalar(2, int)}
    functions = FunctionRegistry([double_once, double])
    # Run one job to learn the cache key its step is saved under, then free the key again.
    first = await jobs(database).create(double_once, inputs)
    assert (await run(database, first, functions, settings=FAST)).state == "succeeded"
    async with database.transaction() as tx:
        key = (await execution.list_cache_entries(tx))[0].cache_key
        recorded = await ledger.get_job_step_request(tx, first, key)
        assert recorded is not None
        await execution.clear_cache_entry(tx, key)
    # A third job holds the key with an equal request, under a lease that is fresh for now.
    holder, holder_attempt = await running_root(database, owner="holder")
    await request(database, holder, holder_attempt, key, recorded.request.bind_type(StepRequest))
    assert await start_step(database, holder, key) is not None
    # The job under test therefore finds the key pending, and nothing pushes it.
    second = await jobs(database).create(double_once, inputs)
    runner = await a_runner(database, second, double_once, double)
    async with runner_task(runner) as outcome:

        async def requested() -> bool:
            async with database.transaction() as tx:
                return await ledger.get_job_step_request(tx, second, key) is not None

        await wait_until(requested)
        assert STEP_CALLS[0] == 1  # nobody is running it for this job
        await age_heartbeat(database, (await active(database, holder)).id, 120)
        await anyio.sleep(3 * FAST.reconcile_interval)
        assert STEP_CALLS[0] == 1  # a stale lease alone changes nothing: the job keeps waiting
        async with database.transaction() as tx:
            await execution.evict(tx, await active(database, holder), "gone")
    assert outcome.settled is not None and outcome.settled.state == "succeeded"
    assert STEP_CALLS[0] == 2  # the eviction freed the key; this job's runner took it over


QUERY_ROWS_TYPE = ArrayType.of(("[id: int]", struct_of(x=int, y=str)))
QUERY_ROWS = Array.from_records(
    [{"id": 1, "x": 10, "y": "p"}, {"id": 2, "x": 20, "y": "q"}], QUERY_ROWS_TYPE
)
QUERY_CHAIN_TYPE = ArrayType.of(("[y: str]", struct_of(n=int, largest=optional(int))))


QUERY_CHAIN_RESULT = Array.from_items([(("q",), {"n": 1, "largest": 20})], QUERY_CHAIN_TYPE)


def chain_of(rows: ArrayHandle[Any]) -> ArrayHandle[Any]:
    """A filter two aggregates read, joined by SQL: the filter is collected into a node of its
    own, and the aggregates are part of the SQL node that reads it twice."""
    kept = rows.query().filter(value().field("x") >= 15).collect()
    by_y = {"y": value().field("y")}
    counts = kept.query().aggregate({"n": count()}, group_by=by_y)
    largest = kept.query().aggregate({"largest": value().field("x").max()}, group_by=by_y)
    return fxtr.sql(
        "SELECT counts.dims, {n: counts.value.n, largest: largest.value.largest} AS value"
        " FROM counts JOIN largest USING (dims)",
        tables={"counts": counts, "largest": largest},
        output_type=QUERY_CHAIN_TYPE,
    ).collect()


@workflow(inputs={"rows": QUERY_ROWS_TYPE}, output=QUERY_CHAIN_TYPE)
async def query_chain(context: WorkflowContext, rows: ArrayHandle[Any]) -> ArrayHandle[Any]:
    return chain_of(rows)


@workflow(inputs={"rows": QUERY_ROWS_TYPE}, output=QUERY_CHAIN_TYPE)
async def gated_query_chain(context: WorkflowContext, rows: ArrayHandle[Any]) -> ArrayHandle[Any]:
    """The chain held open once its queries have answered, so an attempt can be killed after
    running them."""
    BODY_CALLS[0] += 1
    joined = chain_of(rows)
    await joined.observe()  # both query nodes have run by the time this returns
    await gate_open()
    return joined


async def test_a_workflows_queries_run_on_the_engine_and_store_nothing_of_their_own(
    database: Database,
) -> None:
    """A query node is computed like a derived node: its value is not stored for its own sake."""
    job = await jobs(database).create(query_chain, {"rows": QUERY_ROWS})
    settled = await run(database, job, FunctionRegistry([query_chain]), settings=FAST)
    assert settled.state == "succeeded"
    assert await jobs(database).result(job) == QUERY_CHAIN_RESULT
    root = (await jobs(database).describe(job)).invocations["root"]
    assert [nodes.kind_of(n.node) for n in root.nodes if n.value is not None] == ["input"]
    queries = {n.identity: n.node for n in root.nodes if isinstance(n.node, nodes.Query)}
    (sql,) = [query for query in queries.values() if len(query.inputs) == 2]
    (filtered,) = [identity for identity, query in queries.items() if query is not sql]
    assert sql.inputs == (filtered, filtered)  # one filter node, read twice


UNSTORED = EntityID(cid=codec.compute_cid(codec.encode({"$type": "tests.nowhere", "n": 1})))
"""An entity ID no storage holds."""
IDS_OUT = ArrayType.of(("[id: int]", IdSchema()))


def unstored_ids(ids: ArrayHandle[Any]) -> ArrayHandle[Any]:
    """A query that writes an entity ID into every row: any CID, as Python could build."""
    return fxtr.sql(
        "SELECT dims, $ref AS value FROM ids",
        tables={"ids": ids},
        output_type=IDS_OUT,
        parameters={"ref": UNSTORED},
    ).collect()


@step(name="tests.count_ids", inputs={"refs": IDS_OUT}, output=int)
async def count_ids(context: StepContext, refs: Array[Any]) -> int:
    return len(refs)


@workflow(inputs={"ids": IDS_TYPE}, output=int)
async def unstored_to_a_step(context: WorkflowContext, ids: ArrayHandle[int]) -> ArrayHandle[int]:
    return context.run_step("count", count_ids, {"refs": unstored_ids(ids)})


@workflow(inputs={"ids": IDS_TYPE}, output=IDS_OUT)
async def unstored_returned(context: WorkflowContext, ids: ArrayHandle[int]) -> ArrayHandle[Any]:
    return unstored_ids(ids)


@pytest.mark.parametrize("root", [unstored_to_a_step, unstored_returned])
async def test_a_query_naming_an_unstored_entity_fails_the_attempt(
    database: Database, root: Any
) -> None:
    """Storing a query result that names an entity storage lacks, as a step's input or as the
    return, fails the attempt with that refusal; the runner settles rather than raising."""
    job = await jobs(database).create(root, {"ids": IDS})
    settled = await run(database, job, FunctionRegistry([root, count_ids]), settings=FAST)
    assert settled.state == "stopped"
    (attempt,) = await attempts_of(database, job)
    assert attempt.state == "failed"
    assert attempt.error is not None and attempt.error.type_name == "UnknownReferenceError"
    assert STEP_CALLS[0] == 0


@step(name="tests.total", inputs={"counted": QUERY_CHAIN_TYPE}, output=int)
async def total_of(context: StepContext, counted: Array[Any]) -> int:
    """A step reads a query's rows, so the query's result has to become Python values."""
    rows = cast("list[Mapping[str, Any]]", list(counted.raw_values()))
    return sum(int(cast("int", row["n"])) for row in rows)


@workflow(inputs={"rows": QUERY_ROWS_TYPE}, output=int)
async def query_then_step(context: WorkflowContext, rows: ArrayHandle[Any]) -> ArrayHandle[int]:
    """A query node feeding a step, and observed on the way: both need the rows behind it."""
    counted = (
        rows.query()
        .filter(value().field("x") >= 5)
        .aggregate(
            {"n": count(), "largest": value().field("x").max()},
            group_by={"y": value().field("y")},
        )
        .collect()
    )
    observed = await counted.observe()
    assert observed.type.dims[0].name == "y"
    return context.run_step("total", total_of, {"counted": counted})


async def test_a_query_node_can_be_observed_and_read_by_a_step(database: Database) -> None:
    """Observing a query node answers with its rows, and a step handed it receives them."""
    job = await jobs(database).create(query_then_step, {"rows": QUERY_ROWS})
    settled = await run(database, job, FunctionRegistry([query_then_step, total_of]), settings=FAST)
    assert settled.state == "succeeded", await explain(database, job)
    # Both rows pass the filter and group apart, so each group counts one.
    assert await jobs(database).result(job) == Array.scalar(2, int)


def count_queries(monkeypatch: pytest.MonkeyPatch) -> list[QueryPlan]:
    """Record every query the evaluator runs from here on (it still runs them)."""
    ran: list[QueryPlan] = []
    query_arrays = local_query.query_arrays

    def counting(query: QueryPlan, inputs: Sequence[Array[Any]]) -> Array[Any]:
        ran.append(query)
        return query_arrays(query, inputs)

    monkeypatch.setattr(local_query, "query_arrays", counting)
    return ran


async def test_a_later_job_runs_the_same_queries_again(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job over the same arrays runs the queries again rather than reading another job's
    answer, which could differ for SQL that varies."""
    registry = FunctionRegistry([query_chain])
    first = await jobs(database).create(query_chain, {"rows": QUERY_ROWS})
    assert (await run(database, first, registry, settings=FAST)).state == "succeeded"
    ran = count_queries(monkeypatch)

    second = await jobs(database).create(query_chain, {"rows": QUERY_ROWS})
    assert (await run(database, second, registry, settings=FAST)).state == "succeeded"

    assert len(ran) == 2
    assert await jobs(database).result(second) == QUERY_CHAIN_RESULT


async def test_a_second_attempt_runs_its_queries_again(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A query's result is not kept between attempts: a second attempt of the invocation runs
    each query again and reaches the same answer."""
    global GATE
    GATE = anyio.Event()  # never opened: the first attempt is killed with its queries answered
    ran = count_queries(monkeypatch)
    registry = FunctionRegistry([gated_query_chain])
    job = await jobs(database).create(gated_query_chain, {"rows": QUERY_ROWS})
    runner = await a_runner(database, job, gated_query_chain)

    async def both_queries_ran() -> bool:
        return len(ran) == 2

    async with runner_task(runner) as outcome:
        await wait_until(in_the_body)
        await wait_until(both_queries_ran)
        outcome.kill()
    assert outcome.settled is None
    GATE = None
    ran.clear()

    settled = await run(database, job, registry, settings=FAST)
    assert settled.state == "succeeded", await explain(database, job)
    assert [a.state for a in await attempts_of(database, job)] == ["abandoned", "completed"]
    assert len(ran) == 2
    assert await jobs(database).result(job) == QUERY_CHAIN_RESULT


@pytest.mark.parametrize("error", UNREADABLE_REQUEST)
async def test_a_step_whose_request_cannot_be_read_fails_that_attempt_alone(
    database: Database, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    """A recorded request that cannot be turned into a call is this attempt's own failure, and no
    retry fixes it: the row is closed failed rather than abandoned, and the job's other step runs.
    An error left out of that set would abandon the row instead, and reconciliation would hand the
    same unreadable request to attempt after attempt.
    """
    original = PostgresEntityStorage.load
    refused: list[Any] = []

    async def refuse_one_request(self: PostgresEntityStorage, ref: Any, **kwargs: Any) -> Any:
        loader = getattr(ref, "loader", None)
        is_request = loader is not None and loader.static_type_id == StepRequest.fxtr_type_id()
        if is_request and not refused:
            refused.append(ref)  # one of the two mapped steps; the other is left readable
            raise error(f"{ref.entity_id} cannot be read")
        return await original(self, ref, **kwargs)

    monkeypatch.setattr(PostgresEntityStorage, "load", refuse_one_request)
    job = await jobs(database).create(double_each, {"ids": IDS})
    settled = await run(database, job, FunctionRegistry([double_each, double]), settings=FAST)
    assert settled.state == "stopped"  # the failed step leaves the job with nothing left to do
    assert sorted(a.state for a in await step_attempts(database)) == ["completed", "failed"]
    assert STEP_CALLS[0] == 1  # the readable request ran; the unreadable one never reached a body


async def test_what_reading_a_request_that_is_not_one_raises_is_in_the_unreadable_set(
    database: Database,
) -> None:
    """The set above is a list of classes, so a parametrized test over it cannot notice one that
    is missing. This reads an entity that is not a step request at all, the way the runner does,
    and pins what that raises to the set — the case that would otherwise abandon the row and hand
    the same bytes to the next attempt, for as long as the job lives."""
    entities = PostgresEntityStorage(database)
    stored = await entities.store(Array.scalar(1, int))
    async with database.transaction() as tx:
        await entities.flush(tx)

    fresh = PostgresEntityStorage(database)  # not holding what the first one stored
    with pytest.raises(UNREADABLE_REQUEST):
        await fresh.load(stored.entity_id.bind_type(StepRequest))


# ---- the shared entity cache ----

WEIGHTS_TYPE = ArrayType.of(("[weight: int]", int))
WEIGHTS = Array.from_items([((1,), 3), ((2,), 4)], WEIGHTS_TYPE)
MANY_IDS = Array.from_items([((key,), 10 * key) for key in range(1, 9)], IDS_TYPE)


@step(inputs={"x": int, "weights": WEIGHTS_TYPE}, output=int)
async def weigh(context: StepContext, x: int, weights: Array[int]) -> int:
    STEP_CALLS[0] += 1
    return x * sum(int(cast("int", each)) for each in weights.raw_values())


@workflow(inputs={"ids": IDS_TYPE, "weights": WEIGHTS_TYPE}, output=IDS_TYPE)
async def weigh_each(
    context: WorkflowContext, ids: ArrayHandle[int], weights: ArrayHandle[int]
) -> ArrayHandle[int]:
    """A step mapped over ``ids``. Every call also gets all of ``weights``."""
    return context.run_step("weigh", weigh, {"x": ids, "weights": weights}, map_over=["id"])


async def reads_of(
    database: Database, entity_id: EntityID, job: JobID, *functions: Any
) -> tuple[int, JobRunner]:
    """Run a job, one step call at a time, and count how many times Postgres was asked for one
    entity while the job ran.

    Returns:
        The number of reads of the entity, and the runner that ran the job.
    """
    runner = await a_runner(database, job, *functions, limits=RunLimits(steps=1))
    queries = entity_queries(database)
    with anyio.fail_after(30):
        settled = await runner.run()
    assert settled.state == "succeeded", await explain(database, job)
    return queried_cids(queries).count(entity_id.cid), runner


async def weights_as_a_step_call_gets_them(database: Database) -> EntityID:
    """The ID of the ``weights`` input as the evaluator stores it for each call of ``weigh``."""
    return (await PostgresEntityStorage(database).store(WEIGHTS)).entity_id


def keep_no_shared_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the runner's table keep nothing for a mapped step, to show what the table saves."""
    monkeypatch.setattr(
        SharedInputsOfMappedSteps, "add_mapped_step", lambda self, step, inputs: None
    )


async def test_step_calls_do_not_read_an_input_that_they_share(database: Database) -> None:
    """Every call of ``weigh`` gets all of ``weights``. The evaluator adds the step to the
    runner's table when it expands the step, so no call reads the input from Postgres."""
    weights = await weights_as_a_step_call_gets_them(database)
    job = await jobs(database).create(weigh_each, {"ids": MANY_IDS, "weights": WEIGHTS})
    reads, runner = await reads_of(database, weights, job, weigh_each, weigh)
    assert STEP_CALLS[0] == len(MANY_IDS)
    # The one read is the workflow attempt's, which loads its own inputs before it expands the
    # step. The input of the job and the input of each call are the same entity.
    assert reads <= 1
    # The step's run node settled, so the evaluator removed the step from the table.
    assert len(runner._shared_inputs_of_mapped_steps) == 0  # pyright: ignore[reportPrivateUsage]


async def test_without_the_table_each_step_call_reads_an_input_that_the_calls_share(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control of the test above: with nothing in the table, every call reads the shared
    input."""
    keep_no_shared_inputs(monkeypatch)
    weights = await weights_as_a_step_call_gets_them(database)
    job = await jobs(database).create(weigh_each, {"ids": MANY_IDS, "weights": WEIGHTS})
    reads, _ = await reads_of(database, weights, job, weigh_each, weigh)
    assert reads >= len(MANY_IDS)


@dataclasses.dataclass(frozen=True, kw_only=True)
class Scale(DataclassEntity, fxtr_type="test.fxtr.runner.scale"):
    """An entity that a job passes to every call of a mapped step by reference."""

    factor: int


@step()
async def scale(context: StepContext, x: int, by: Scale) -> int:
    STEP_CALLS[0] += 1
    return x * by.factor


@workflow()
async def scale_each(
    context: WorkflowContext,
    ids: Annotated[ArrayHandle[int], "[id: int]"],
    by: Annotated[ArrayHandle[BoundID[Scale]], "[]"],
) -> Annotated[ArrayHandle[int], "[id: int]"]:
    """A step mapped over ``ids``. Every call also gets a reference to one ``Scale``."""
    return context.run_step("scale", scale, {"x": ids, "by": by}, map_over=["id"])


async def a_job_that_scales(database: Database) -> tuple[JobID, EntityID]:
    """Create a ``scale_each`` job over ``MANY_IDS``.

    Returns:
        The job, and the ID of the ``Scale`` that every call of ``scale`` gets a reference to.
    """
    store = PostgresEntityStorage(database)
    by = await store.store(Scale(factor=3))
    inputs = {"ids": MANY_IDS, "by": Array.scalar(by, BoundID[Scale])}
    return await Jobs(database, store).create(scale_each, inputs), by.entity_id


async def test_the_entity_that_a_shared_input_refers_to_is_read_once(database: Database) -> None:
    """Every call of ``scale`` gets the same reference to a ``Scale``, and loads the ``Scale``
    for its ``by`` parameter. The table keeps what a shared input refers to, so only the first
    call reads the ``Scale`` from Postgres."""
    job, by = await a_job_that_scales(database)
    reads, runner = await reads_of(database, by, job, scale_each, scale)
    assert STEP_CALLS[0] == len(MANY_IDS)
    assert reads == 1
    assert len(runner._shared_inputs_of_mapped_steps) == 0  # pyright: ignore[reportPrivateUsage]


async def test_without_the_table_each_step_call_reads_the_entity_that_a_shared_input_refers_to(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    keep_no_shared_inputs(monkeypatch)
    job, by = await a_job_that_scales(database)
    reads, _ = await reads_of(database, by, job, scale_each, scale)
    assert reads >= len(MANY_IDS)


# ---- grouped starts ----


async def step_states(database: Database) -> list[str]:
    """The state of every step attempt, sorted."""
    async with database.transaction() as tx:
        rows = await tx.execute(select(attempts.c.state).where(attempts.c.kind == "step"))
        return sorted(row.state for row in rows)


def record_grouped_starts(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record the keys of every call of ``execution.start_step_attempts``, in the returned list."""
    calls: list[list[str]] = []
    start = execution.start_step_attempts

    async def recorded(tx: Transaction, job_attempt: Any, cache_keys: Any) -> Any:
        calls.append(list(cache_keys))
        return await start(tx, job_attempt, cache_keys)

    monkeypatch.setattr(execution, "start_step_attempts", recorded)
    return calls


async def test_step_attempts_that_are_ready_at_the_same_moment_start_together(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The calls of a mapped step become ready together, and the start worker starts the ones
    that have a slot in one transaction."""
    calls = record_grouped_starts(monkeypatch)
    job = await jobs(database).create(weigh_each, {"ids": MANY_IDS, "weights": WEIGHTS})
    with anyio.fail_after(30):
        settled = await run(database, job, FunctionRegistry([weigh_each, weigh]))
    assert settled.state == "succeeded", await explain(database, job)
    assert STEP_CALLS[0] == len(MANY_IDS)
    assert sum(len(keys) for keys in calls) == len(MANY_IDS)
    assert len(calls) < len(MANY_IDS) and max(len(keys) for keys in calls) > 1


async def test_a_grouped_start_that_fails_starts_each_step_alone(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the transaction of a grouped start raises, the runner starts each step of the group in
    a transaction of its own, and the job goes on."""
    start = execution.start_step_attempts
    refused: list[int] = []

    async def refuse_groups(tx: Transaction, job_attempt: Any, cache_keys: Any) -> Any:
        if len(cache_keys) > 1:
            refused.append(len(cache_keys))
            raise RuntimeError("a grouped start that fails")
        return await start(tx, job_attempt, cache_keys)

    monkeypatch.setattr(execution, "start_step_attempts", refuse_groups)
    job = await jobs(database).create(weigh_each, {"ids": MANY_IDS, "weights": WEIGHTS})
    with anyio.fail_after(30):
        settled = await run(database, job, FunctionRegistry([weigh_each, weigh]))
    assert settled.state == "succeeded", await explain(database, job)
    assert refused and STEP_CALLS[0] == len(MANY_IDS)


async def test_a_start_that_commits_after_a_second_interrupt_is_abandoned(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second interrupt comes while the start worker starts a group. The start commits for
    every key of the group. Each item task then abandons its attempt, so no row stays
    ``running``, and no step function runs."""
    job = await jobs(database).create(weigh_each, {"ids": MANY_IDS, "weights": WEIGHTS})
    runner = await a_runner(database, job, weigh_each, weigh)
    start = execution.start_step_attempts
    interrupted: list[int] = []

    async def interrupt_twice(tx: Transaction, job_attempt: Any, cache_keys: Any) -> Any:
        started = await start(tx, job_attempt, cache_keys)
        if not interrupted:
            interrupted.append(len(cache_keys))
            runner.interrupt()
            runner.interrupt()
        return started

    monkeypatch.setattr(execution, "start_step_attempts", interrupt_twice)
    with anyio.fail_after(30):
        async with runner_task(runner) as outcome:
            pass
    assert outcome.error is None
    assert outcome.settled is not None and outcome.settled.state == "cancelled"
    assert interrupted == [len(MANY_IDS)]
    assert await step_states(database) == ["abandoned"] * len(MANY_IDS)
    assert STEP_CALLS[0] == 0


async def test_a_queued_step_has_no_task(database: Database) -> None:
    """A step that waits for a slot is only its key in the runner's queue. The runner starts an
    item task for a step when the step has a slot."""
    global GATE
    GATE = anyio.Event()  # holds the one running step open, so the other steps keep waiting
    job = await jobs(database).create(double_each, {"ids": STAGGERED_IDS})
    runner = await a_runner(database, job, double_each, double, limits=RunLimits(steps=1))
    async with runner_task(runner) as outcome:
        await wait_until_a_step_runs(database)
        queued = len(runner._step_queue)  # pyright: ignore[reportPrivateUsage]
        item_tasks = len(runner._item_scopes)  # pyright: ignore[reportPrivateUsage]
        GATE.set()
    assert queued == len(STAGGERED_IDS) - 1
    assert item_tasks == 2  # the workflow's item task, and the item task of the step that runs
    assert outcome.settled is not None and outcome.settled.state == "succeeded"
    assert STEP_CALLS[0] == len(STAGGERED_IDS) and STEPS_AT_ONCE[0] == 1


async def test_an_interrupt_drops_the_steps_that_wait_for_a_slot(database: Database) -> None:
    """The first interrupt lets the running step finish and starts none of the queued steps."""
    global GATE
    GATE = anyio.Event()
    job = await jobs(database).create(double_each, {"ids": STAGGERED_IDS})
    runner = await a_runner(database, job, double_each, double, limits=RunLimits(steps=1))
    async with runner_task(runner) as outcome:
        await wait_until_a_step_runs(database)
        runner.interrupt()
        await anyio.sleep(0.2)
        assert not runner._step_queue  # pyright: ignore[reportPrivateUsage]
        GATE.set()
    assert outcome.settled is not None and outcome.settled.state == "cancelled"
    assert STEP_CALLS[0] == 1
    assert await step_states(database) == ["completed"]


async def test_the_runners_workers_have_stopped_when_the_run_returns(database: Database) -> None:
    job = await jobs(database).create(weigh_each, {"ids": MANY_IDS, "weights": WEIGHTS})
    runner = await a_runner(database, job, weigh_each, weigh)
    with anyio.fail_after(30):
        assert (await runner.run()).state == "succeeded"
    assert runner._completions_stopped  # pyright: ignore[reportPrivateUsage]
    assert not runner._grouped_entity_reads._running  # pyright: ignore[reportPrivateUsage]
    assert not runner._live and not runner._step_queue  # pyright: ignore[reportPrivateUsage]


# ---- grouped completions ----


def spy_on_completion_groups(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record the size of every call of ``close_group_as_completed`` that the runner makes, in the
    returned list."""
    sizes: list[int] = []
    write = runner_module.close_group_as_completed

    async def recorded(database: Database, completions: Any) -> Any:
        sizes.append(len(completions))
        return await write(database, completions)

    monkeypatch.setattr(runner_module, "close_group_as_completed", recorded)
    return sizes


async def test_step_attempts_that_finish_at_the_same_moment_complete_together(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The calls of a mapped step finish close together. The first one to finish is written
    alone at once, and the ones that finish during that write share the next one."""
    sizes = spy_on_completion_groups(monkeypatch)
    job = await jobs(database).create(weigh_each, {"ids": MANY_IDS, "weights": WEIGHTS})
    with anyio.fail_after(30):
        settled = await run(database, job, FunctionRegistry([weigh_each, weigh]))
    assert settled.state == "succeeded", await explain(database, job)
    assert sum(sizes) == len(MANY_IDS)
    assert len(sizes) < len(MANY_IDS) and max(sizes) > 1


async def test_a_grouped_completion_that_fails_completes_each_step_alone(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the write of a grouped completion raises, the runner writes each completion of the
    group alone. No result is lost, and no step runs again."""
    write = runner_module.close_group_as_completed
    refused: list[int] = []

    async def refuse_groups(database: Database, completions: Any) -> Any:
        if len(completions) > 1:
            refused.append(len(completions))
            raise RuntimeError("a grouped completion that fails")
        return await write(database, completions)

    monkeypatch.setattr(runner_module, "close_group_as_completed", refuse_groups)
    job = await jobs(database).create(weigh_each, {"ids": MANY_IDS, "weights": WEIGHTS})
    with anyio.fail_after(30):
        settled = await run(database, job, FunctionRegistry([weigh_each, weigh]))
    assert settled.state == "succeeded", await explain(database, job)
    assert refused and STEP_CALLS[0] == len(MANY_IDS)


async def test_a_completion_that_commits_for_a_cancelled_item_task_is_kept(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An item task is cancelled while a grouped completion holds its result. The grouped
    completion commits for every attempt of the group, so the result is kept, and the step does
    not run again."""
    job = await jobs(database).create(weigh_each, {"ids": MANY_IDS, "weights": WEIGHTS})
    runner = await a_runner(database, job, weigh_each, weigh)
    write = runner_module.close_group_as_completed
    cancelled: list[str] = []

    async def cancel_one(database: Database, completions: Any) -> Any:
        answers = await write(database, completions)
        if not cancelled and len(completions) > 1:
            attempt, _ = completions[-1]
            cancelled.append(attempt.cache_key)
            item = execution.StartStep(attempt.cache_key)
            runner._item_scopes[item].cancel()  # pyright: ignore[reportPrivateUsage]
        return answers

    monkeypatch.setattr(runner_module, "close_group_as_completed", cancel_one)
    with anyio.fail_after(30):
        async with runner_task(runner) as outcome:
            pass
    assert outcome.error is None
    assert outcome.settled is not None and outcome.settled.state == "succeeded", await explain(
        database, job
    )
    (key,) = cancelled
    async with database.transaction() as tx:
        rows = (await tx.execute(select(attempts.c.state).where(attempts.c.cache_key == key))).all()
    assert [row.state for row in rows] == ["completed"]
    assert STEP_CALLS[0] == len(MANY_IDS)


@step(inputs={"x": int}, output=int)
async def one_early(context: StepContext, x: int) -> int:
    if x > 1:
        await anyio.sleep(0.5)  # the call for 1 finishes long before the other calls
    return x


@workflow(inputs={"ids": IDS_TYPE}, output=IDS_TYPE)
async def one_early_each(context: WorkflowContext, ids: ArrayHandle[int]) -> ArrayHandle[int]:
    """A mapped step whose first call finishes early, so its result is written alone."""
    return context.run_step("one_early", one_early, {"x": ids}, map_over=["id"])


async def test_a_killed_runner_records_the_results_that_wait(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner's task is cancelled while one group of results is written and the other
    results wait. The completion worker writes all of them before it stops, so no result is
    lost."""
    job = await jobs(database).create(one_early_each, {"ids": STAGGERED_IDS})
    runner = await a_runner(database, job, one_early_each, one_early)
    write = runner_module.close_group_as_completed
    sizes: list[int] = []
    runs: list[Any] = []

    async def kill_during_the_first_write(database: Database, completions: Any) -> Any:
        sizes.append(len(completions))
        if len(sizes) == 1:
            # Wait until every other step attempt has handed in its result.
            waiting = runner._completions  # pyright: ignore[reportPrivateUsage]
            while len(waiting) < len(STAGGERED_IDS) - len(completions):
                await anyio.sleep(0.01)
            runs[0].kill()
        return await write(database, completions)

    monkeypatch.setattr(runner_module, "close_group_as_completed", kill_during_the_first_write)
    with anyio.fail_after(30):
        async with runner_task(runner) as outcome:
            runs.append(outcome)
    assert outcome.settled is None and outcome.error is None  # the task was cancelled
    assert sum(sizes) == len(STAGGERED_IDS) and len(sizes) > 1
    assert await step_states(database) == ["completed"] * len(STAGGERED_IDS)


async def test_a_result_that_a_killed_runner_cannot_record_in_time_is_abandoned(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner's task is cancelled, and the write of the results that wait does not return.
    The completion worker gives up after the teardown time. Each attempt whose result was not
    recorded is then abandoned, so no row stays ``running``."""
    monkeypatch.setattr(runner_module, "ATTEMPT_TEARDOWN_SECONDS", 1.0)
    job = await jobs(database).create(one_early_each, {"ids": STAGGERED_IDS})
    runner = await a_runner(database, job, one_early_each, one_early)
    write = runner_module.close_group_as_completed
    sizes: list[int] = []
    runs: list[Any] = []

    async def kill_then_hang(database: Database, completions: Any) -> Any:
        sizes.append(len(completions))
        if len(sizes) > 1:
            await anyio.sleep_forever()
        waiting = runner._completions  # pyright: ignore[reportPrivateUsage]
        while len(waiting) < len(STAGGERED_IDS) - len(completions):
            await anyio.sleep(0.01)
        runs[0].kill()
        return await write(database, completions)

    monkeypatch.setattr(runner_module, "close_group_as_completed", kill_then_hang)
    with anyio.fail_after(30):
        async with runner_task(runner) as outcome:
            runs.append(outcome)
    assert outcome.settled is None and outcome.error is None
    recorded, lost = sizes[0], len(STAGGERED_IDS) - sizes[0]
    assert lost > 0
    assert await step_states(database) == ["abandoned"] * lost + ["completed"] * recorded
