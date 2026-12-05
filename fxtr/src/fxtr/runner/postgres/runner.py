"""The job runner: one process running one job.

**What a runner is.** A job is run in episodes; each episode is a *job attempt*, owned by the
process that runs it. A :class:`JobRunner` is that process's side of one job attempt: it holds
the job attempt's lease by heartbeating, decides *when* each unit of due work starts and how many
run at once, runs every attempt's body in this process through a
:data:`~fxtr.runner.driver.RunExecutor`, and stops when the job attempt is settled. It decides
nothing about *what* is due or whether starting it is allowed: that is the execution policy in
:mod:`fxtr.runner.postgres.execution`, which this module is written against (read its module
docstring first; the terms below are defined there).

**Where work comes from.** The database holds no queue. What the job attempt is due to start is
derivable (:func:`~fxtr.runner.postgres.execution.pending_work`), and the runner keeps an
in-process queue of work items, :class:`~fxtr.runner.postgres.execution.StartInvocation` and
:class:`~fxtr.runner.postgres.execution.StartStep`, fed four ways. At startup the runner *seeds*
the queue from ``pending_work``. While it runs, the evaluator of each attempt *pushes* the work it
creates, the children and runnable step requests of an expansion, through the :class:`WorkSink`
this runner is to it, from the creating transaction's commit callback, so work is queued where its
ledger fact is written. An evaluator that finds a target due with nothing running it, which
happens when another job's attempt at a shared cache key ended without a result, pushes that too.
And the runner *reconciles*: it re-derives everything due whenever it has nothing live and no step
queued, and on an
interval, as a safety net for anything the other three missed. The runner skips the timed pass
while a step waits for a slot (:meth:`JobRunner._timed_reconcile_due`). The queue is an ordered
set, kept in two parts, one for workflow items and one for step items: an item already queued
or running is not queued again, and items start in the order they
arrived; starting an item is idempotent in the database (``start_attempt`` inserts nothing when the
invocation is already running or the step resolved otherwise), so a stale or duplicate item costs
one refused transaction and nothing else.

An item is *held* (:meth:`JobRunner.holds`) from the moment it is queued until its task ends.
While the runner holds an item, what becomes of its target is a commit of this process, and when
it stops holding it, for whatever reason, it wakes a topic that the target's evaluator hears. For
an item whose task ends, that is the target's topic. When the runner forgets its whole queue (a
drain), that is the job attempt's topic, which makes every evaluator look at all its targets
(:meth:`JobRunner._drain`). An evaluator relies on both: it does not poll for a target the runner
holds.

**How work runs.** :meth:`JobRunner.run` opens one task group. The group holds the heartbeat
task, three worker tasks, and one *item task* for each work item that runs. The scheduling loop
runs in the runner's own task.

A workflow item gets its item task as soon as it is queued (workflow bodies are unbounded, since
they are coordination that mostly waits and bounding them could stall a job). The item task
starts the attempt in one transaction, then *is* the attempt task: it builds the live attempt,
runs its body and helper tasks in one task group, waits for the attempt to have ended, and
finally makes sure its outcome is in the ledger (see :mod:`fxtr.runner.postgres.attempts` for
the end-and-close lifecycle: the task is the closer of last resort, under a shield with a
deadline, so an attempt's row never stays ``running`` after its task ends, whatever cancelled
it).

A step item waits in the queue as its key alone, with no task, until one of the slots of the
step limit is free (steps are the expensive resource). An item counts as *live* from the moment
its task is spawned, or for a step from the moment the start worker takes its key, until the
task ends. So the loop never mistakes an item in its start transaction for nothing.

The three worker tasks each do the work of many step attempts in one go:

* *The start worker* (:meth:`JobRunner._start_queued_steps`) takes as many queued step keys as
  there are free slots, starts their attempts in one transaction, and then spawns an item task
  for each. So no step attempt is marked as running before it can run.
* *The completion worker* (:meth:`JobRunner._write_queued_completions`) records the results that
  step attempts hand in, as one group. A step attempt holds its slot until its result is
  recorded.
* *The grouped entity reads* (:class:`~fxtr.runner.postgres.entities.GroupedEntityReads`) read
  the entities that attempts load at the same moment with one query.

None of the three has a timer. A group is what arrived while the group before was done, so work
that arrives alone is done at once.

**Settling.** A job attempt is *settled* when it leaves ``active`` for ``succeeded`` (the root
invocation has its result), ``stopped`` (nothing of the job is running and nothing is due) or
``cancelled`` (a person stopped it), and a runner runs exactly as long as its job attempt is
active, then finishes what it has live and exits. Settling ``succeeded`` or ``stopped`` is this
runner's job, through :func:`~fxtr.runner.postgres.execution.settle`, which owns the rule and, when
it does not settle, hands back what is due: settling and reconciling are one lock-first pass over
the durable state. The loop makes that pass whenever it has nothing live and no step queued, and
on the reconciliation interval, so an episode that starts nothing at all (every item refused)
still settles, and a job
whose last item ends settles at once. The loop does not make the pass as each item ends, and
closing an attempt does not settle: the pass reads the whole job while holding the job attempt's
row, which every start and ending waits for, so a pass per ending would make a job of N steps cost
N passes over N requests.

**Stopping.** Four things end a run, and they differ in who settled the job attempt and whether
this runner may still finish what it has live:

* *The work finished.* The loop settled the job attempt ``succeeded`` or ``stopped``; nothing is
  live; :meth:`JobRunner.run` returns it.
* *Interrupted here* (what a Ctrl-C handler calls, :meth:`JobRunner.interrupt`). The first call
  settles the job attempt ``cancelled`` and *drains*: nothing more starts, the heartbeat continues,
  and live item tasks finish (a step in flight completes and its result is on the cache entry for
  the job to take when it is next run). The second call cancels the item tasks, whose attempts are
  then abandoned. Cancelling the runner's task from outside is the abrupt form of the second call,
  and the shielded ``finally`` of :meth:`JobRunner.run` still settles the job attempt ``cancelled``
  if nothing else did, so a later resume needs no takeover.
* *Cancelled elsewhere.* The heartbeat reports a settled state: another process soft-cancelled the
  job (:func:`~fxtr.runner.postgres.execution.cancel`). The runner drains as for the first
  interrupt.
* *Evicted.* The heartbeat's conditional update finds no row, or the reconcile pass reads the job
  attempt as evicted: a takeover by a resume elsewhere, or a hard cancel, abandoned everything this
  runner owned and settled the job attempt. The runner cancels its tasks (each attempt's teardown
  finds its row already abandoned and closes locally), settles nothing, and raises
  :class:`JobEvictedError`.

The heartbeat is this runner's main channel for the last two: it refreshes the lease so a human or
a resume can tell the process is alive, and its return value is how the runner learns it was
cancelled or evicted. The runner never judges anyone else's lease.
"""

from __future__ import annotations

import dataclasses
import itertools
import logging
import os
import socket
import uuid
from collections.abc import Sequence
from contextlib import AsyncExitStack
from datetime import timedelta
from typing import Any, Protocol

import anyio
import anyio.abc
import anyio.lowlevel

from fxtr.core.entities import BoundID
from fxtr.core.entity_data import EntityNotFoundError, InvalidEntityDataError
from fxtr.entity_defns.array import Array, ArrayError
from fxtr.entity_defns.dataclass_bases import ConversionError
from fxtr.experiment.registry import GLOBAL_REGISTRY, FunctionRegistry
from fxtr.project.code_version import CodeVersion
from fxtr.runner.assembly import StepRun
from fxtr.runner.driver import RunExecutor, drive_workflow_attempt, in_process_executor
from fxtr.runner.limits import DEFAULT_STEP_LIMIT, DEFAULT_WORKERS
from fxtr.runner.postgres import execution, ledger
from fxtr.runner.postgres.attempts import (
    Abandoned,
    Attempt,
    Completed,
    Failed,
    Interrupted,
    Outcome,
    StepAttempt,
    close_group_as_completed,
)
from fxtr.runner.postgres.database import Database
from fxtr.runner.postgres.entities import GroupedEntityReads, PostgresEntityStorage
from fxtr.runner.postgres.evaluator import Dag, Evaluator, NodeState
from fxtr.runner.postgres.execution import (
    JobAttemptRecord,
    StaleAttemptError,
    Started,
    StartedStep,
    StartInvocation,
    StartStep,
    WorkItem,
)
from fxtr.runner.postgres.ledger import JobID
from fxtr.runner.postgres.recorder import Recorder
from fxtr.runner.postgres.shared_inputs_of_mapped_steps import SharedInputsOfMappedSteps
from fxtr.runner.session import (
    AttemptError,
    AttemptID,
    RunnerError,
    StepAssignment,
)
from fxtr.runner.steps import StepRequest
from fxtr.runner.worker_pool import WorkerPool

logger = logging.getLogger(__name__)

ATTEMPT_TEARDOWN_SECONDS = 30.0
"""How long an item task's ``finally`` may spend closing its attempt's outcome, and the runner's
own ``finally`` settling its job attempt, before giving up (what is left running is then a
takeover's to sweep)."""

UNREADABLE_REQUEST = (
    EntityNotFoundError,  # storage does not have the entity the ledger names
    InvalidEntityDataError,  # what it has is not a tagged entity
    ConversionError,  # the conversion layer's boundary: it is not a StepRequest
    ArrayError,  # its inputs are not the arrays a step can be called with
    ledger.LedgerError,  # the ledger disagrees with itself about the call
)
"""Reading a step's recorded request produced something it cannot be called from.

Every one of these says the record is wrong, not that reading it went wrong, so retrying reads
the same bytes to the same end: the runner fails the attempt instead of abandoning the row for
another try. Anything else — a database that faltered, most of all — is left to propagate, so
that row is abandoned and reconciliation picks it up again.
"""


class JobEvictedError(RunnerError):
    """The runner lost the job: its job attempt was evicted (a takeover or a hard cancel), so
    nothing it still holds may write. Whatever it was running has been abandoned by the evictor."""


@dataclasses.dataclass(frozen=True)
class RunLimits:
    """How much of a job runs at once.

    Attributes:
        steps: Step attempts running concurrently, in all workers. Workflow bodies are not
            limited: they are coordination, cheap and mostly waiting, and bounding them could
            stall a job whose running bodies all wait on work that is not started. With one
            worker, every body runs on this process's event loop, so the limit pays off for steps
            that await (a model's API, say) and does nothing for CPU-bound ones.
        workers: How many processes run step bodies. With 1, they run in this process. With
            more, a :class:`~fxtr.runner.worker_pool.WorkerPool` runs them in that many worker
            processes, and workflow bodies stay in this process. A client or :func:`run_job` that
            is given these limits owns the pool.
    """

    steps: int = DEFAULT_STEP_LIMIT
    workers: int = DEFAULT_WORKERS

    def __post_init__(self) -> None:
        if self.steps < 1:
            raise ValueError("RunLimits.steps must be at least 1")
        if self.workers < 1:
            raise ValueError("RunLimits.workers must be at least 1")


@dataclasses.dataclass(frozen=True)
class RunnerSettings:
    """The runner's clocks, in seconds.

    Attributes:
        heartbeat_interval: Between refreshes of the lease.
        reconcile_interval: How long the scheduling loop lets pass without re-deriving what is
            due; it also re-derives whenever nothing is live and no step is queued. Also how
            long an evaluator lets
            pass without judging its targets again while this process runs all of them: both
            are safety nets for a wake that was missed. The scheduling loop skips the timed
            reconcile pass while a step waits for a slot (:meth:`JobRunner._timed_reconcile_due`).
        poll_interval: The evaluators' fallback wait for a change made in another process,
            while they wait on a step another job's process is computing.
    """

    heartbeat_interval: float = 5.0
    reconcile_interval: float = 10.0
    poll_interval: float = 0.5


class WorkSink(Protocol):
    """Where a transaction that created work pushes it: the runner's queue."""

    def enqueue(self, item: WorkItem) -> None:
        """Queue one unit of work, if it is not queued or running already."""
        ...

    def holds(self, item: WorkItem) -> bool:
        """Whether the item is queued or running here. While it is, what becomes of it is a
        commit of this process, and when it no longer is, its topic or the job attempt's topic
        is woken: whoever waits on its target need not poll for it."""
        ...


def default_owner() -> str:
    """An owner string for this process: its host, its pid, and a random token, so two runs of one
    process are told apart."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class JobRunner:
    """One process's episode of running a job (see the module docstring).

    Args:
        database: The runner's database.
        job_attempt: The job attempt this runner owns, as :func:`run_job` (or
            :func:`~fxtr.runner.postgres.execution.resume`) created it. Its ``owner`` is what the
            heartbeat refreshes the lease under.
        execute: How to execute one run of a body.
        limits: How much runs at once.
        settings: The clocks.
        verify_determinism: Whether every workflow attempt's return is held until a verification
            run has executed the body again and done the same things (see
            :mod:`fxtr.runner.assembly`).
    """

    def __init__(
        self,
        database: Database,
        job_attempt: JobAttemptRecord,
        *,
        execute: RunExecutor,
        limits: RunLimits = RunLimits(),
        settings: RunnerSettings = RunnerSettings(),
        verify_determinism: bool = True,
    ) -> None:
        self._database = database
        self._job_attempt = job_attempt
        self._execute = execute
        self._settings = settings
        self._verify_determinism = verify_determinism
        if limits.steps < 1:
            raise ValueError("limits.steps must be at least 1")
        self._max_steps = limits.steps
        # How many step items hold a slot: each one from the moment the start worker takes it
        # from the queue until its task ends.
        self._running_steps = 0
        # Two ordered sets: items start in arrival order. The scheduling loop starts a task for
        # each workflow item at once. A step item waits here, as its key alone, until the start
        # worker has a slot for it.
        self._queue: dict[StartInvocation, None] = {}
        self._step_queue: dict[StartStep, None] = {}
        self._slot_or_step = anyio.Event()  # wakes the start worker
        # The step attempts that have a result to record, with the result.
        self._completions: list[tuple[StepAttempt, BoundID[Array[Any]]]] = []
        self._completion_queued = anyio.Event()  # wakes the completion worker
        self._completions_stopped = False
        self._grouped_entity_reads = GroupedEntityReads(database)
        # The inputs that the calls of a mapped step share. The evaluators hold them here, and
        # the entity stores of the attempts read them from here.
        self._shared_inputs_of_mapped_steps = SharedInputsOfMappedSteps()
        self._live: set[WorkItem] = set()
        self._item_scopes: dict[WorkItem, anyio.CancelScope] = {}
        self._wake = anyio.Event()
        self._tg: anyio.abc.TaskGroup | None = None
        self._next_reconcile = anyio.current_time()  # due at once: the first pass is the seed
        self._interrupts = 0
        self._stopping = False
        self._evicted = False
        self._settled: JobAttemptRecord | None = None  # the job attempt as the run ended

    @property
    def job_attempt(self) -> JobAttemptRecord:
        """The job attempt this runner owns, as it was when the runner took it."""
        return self._job_attempt

    @property
    def job_id(self) -> JobID:
        return self._job_attempt.job_id

    # ---- the queue ----

    def enqueue(self, item: WorkItem) -> None:
        """Queue one unit of work (:class:`WorkSink`). Idempotent: an item already queued or
        running under this runner is ignored, and so is anything arriving while it drains."""
        if self._stopping or self.holds(item):
            return
        if isinstance(item, StartStep):
            self._step_queue[item] = None
            self._slot_or_step.set()
        else:
            self._queue[item] = None
        self._signal()

    def holds(self, item: WorkItem) -> bool:
        """Whether the item is queued or running under this runner (:class:`WorkSink`)."""
        return item in self._queue or item in self._step_queue or item in self._live

    def interrupt(self) -> None:
        """Ask the runner to stop, as a Ctrl-C does. The first call settles the job attempt
        ``cancelled`` and drains: nothing more is started, and the item tasks already running are
        left to finish. A second call stops them too, abandoning their attempts. Idempotent
        afterwards. Call it on the event loop's thread (from a handler installed with
        ``anyio.open_signal_receiver`` or the loop's own signal handling, not a raw
        ``signal.signal`` handler): it touches the loop's primitives."""
        self._interrupts += 1
        if self._interrupts > 1:
            for scope in list(self._item_scopes.values()):
                scope.cancel()
        self._signal()

    def _signal(self) -> None:
        """Wake the scheduling loop: something it can act on changed."""
        self._wake.set()

    # ---- running ----

    async def run(self) -> JobAttemptRecord:
        """Run the job until its job attempt settles, and return it as settled.

        Returns:
            The job attempt, settled ``succeeded``, ``stopped``, or ``cancelled``.

        Raises:
            JobEvictedError: If the lease was taken away while the runner held it.
        """
        try:
            async with anyio.create_task_group() as tg:
                self._tg = tg
                tg.start_soon(self._heartbeat)
                tg.start_soon(self._grouped_entity_reads.run)
                tg.start_soon(self._start_queued_steps)
                tg.start_soon(self._write_queued_completions)
                self._settled = await self._schedule()
                tg.cancel_scope.cancel()  # only the heartbeat and the three workers are left
        finally:
            self._tg = None
            if self._settled is None and not self._evicted:
                # Stopped without settling: cancelled from outside, or the loop raised. Leave the
                # job attempt settled all the same, so a later resume needs no takeover. A failure
                # here must not hide what stopped the run: a takeover settles it later anyway.
                with anyio.move_on_after(ATTEMPT_TEARDOWN_SECONDS, shield=True):
                    try:
                        await self._cancel_self("the runner stopped")
                    except Exception:
                        logger.exception("could not settle job attempt %s", self._job_attempt.id)
        if self._settled is None:
            # Raised out here rather than in the loop, so the caller sees the error itself and not
            # the task group's group.
            raise JobEvictedError(await self._eviction_reason())
        return self._settled

    async def _schedule(self) -> JobAttemptRecord | None:
        """The scheduling loop: keep the queue moving, settle when there is nothing left, and
        return the settled job attempt, or ``None`` if the lease was taken away. Runs in the
        runner's own task; the item tasks it starts run beside it."""
        while True:
            if self._evicted:
                return None
            if self._interrupts > 0 and not self._stopping:
                await self._cancel_self("interrupted")
            if not (self._live or self._step_queue) or self._timed_reconcile_due():
                settled = await self._reconcile()
                if self._evicted:
                    return None
                if settled is not None and not self._live:
                    return settled
            if not self._stopping:
                self._start_queued()
            await self._wait(until=self._next_reconcile)

    def _timed_reconcile_due(self) -> bool:
        """Decide whether the scheduling loop runs a timed reconcile pass now.

        A reconcile pass re-reads the whole job from the database, to find work that is missing
        from the runner's queue (:meth:`_reconcile`). The scheduling loop runs a timed pass once
        per ``reconcile_interval``, except while a step waits in the queue for a slot
        (``RunLimits.steps``). A waiting step proves that the queue has work, so the scheduling
        loop skips the pass and asks again one interval later.
        """
        now = anyio.current_time()
        if now < self._next_reconcile:
            return False
        # PERF: no step can start or finish while a reconcile pass reads the job. Without this
        # skip, the passes of a job with 100,000 step calls took 33 s in total, and the total
        # grows with the square of the job's size.
        # ``test_no_timed_reconciliation_runs_while_steps_wait_for_a_slot`` fails if the skip
        # goes.
        if not self._step_queue:
            return True
        self._next_reconcile = now + self._settings.reconcile_interval
        return False

    async def _wait(self, *, until: float) -> None:
        """Wait until something the loop acts on may have changed (an enqueue, an item task
        ending, the heartbeat, an interrupt), or until the clock reaches ``until``."""
        wake = self._wake
        if not wake.is_set():
            with anyio.move_on_after(max(0.0, until - anyio.current_time())):
                await wake.wait()
        self._wake = anyio.Event()

    async def _reconcile(self) -> JobAttemptRecord | None:
        """One pass of the policy over the durable state, in one transaction that takes the job
        attempt's row first (:func:`~fxtr.runner.postgres.execution.settle`): settle the job
        attempt if the job is finished or nothing is left, else enqueue everything due. The first
        pass is the seed. Schedules the next interval pass.

        Returns:
            The job attempt once it is no longer active, whichever way that happened: this pass
            settled it, or another process cancelled it. ``None`` while the episode is still
            going, and when the job attempt was evicted (the pass may see that before the
            heartbeat does; it is the same eviction, and the run ends the same way).
        """
        self._next_reconcile = anyio.current_time() + self._settings.reconcile_interval
        async with self._database.transaction() as tx:
            found = await execution.settle(tx, self.job_id)
            current = await execution.get_job_attempt(tx, self._job_attempt.id)
        if current.evicted:
            self._evicted = True
            return None
        for item in found.due:
            self.enqueue(item)  # ignored while draining
        return None if current.active else current

    def _start_queued(self) -> None:
        """Start an item task per queued workflow item. The item counts as live from here, before
        its task has run at all, so the settle check cannot mistake a task in its start
        transaction for nothing. The start worker starts the queued step items
        (:meth:`_start_queued_steps`)."""
        assert self._tg is not None
        while self._queue:
            item = next(iter(self._queue))
            del self._queue[item]
            self._live.add(item)
            self._tg.start_soon(self._run_workflow_item, item)

    async def _cancel_self(self, reason: str) -> None:
        """Settle the job attempt ``cancelled`` and drain: start nothing more, keep heartbeating,
        let the live item tasks finish. A no-op on a job attempt that has settled already (someone
        else cancelled it, or it succeeded)."""
        self._drain()
        async with self._database.transaction() as tx:
            job_attempt = await execution.get_job_attempt(tx, self._job_attempt.id)
            if job_attempt.active:
                await execution.cancel(tx, job_attempt, hard=False, reason=reason)

    def _drain(self) -> None:
        """Start nothing more: forget every queued item. The live item tasks go on.

        The runner no longer holds the items that it forgets (:meth:`holds`), so this method
        wakes the job attempt's topic. An evaluator that hears that topic looks at every target
        that it waits on. One wake serves the whole queue, however many items it had.
        """
        self._stopping = True
        self._queue.clear()
        self._step_queue.clear()
        self._database.wake(execution.job_attempt_topic(self.job_id))

    async def _eviction_reason(self) -> str:
        async with self._database.transaction() as tx:
            job_attempt = await execution.get_job_attempt(tx, self._job_attempt.id)
        return (
            f"Job attempt {job_attempt.id} of job {job_attempt.job_id} was evicted:"
            f" {job_attempt.evicted_reason}"
        )

    # ---- the heartbeat ----

    async def _heartbeat(self) -> None:
        """Refresh the lease on its interval until the runner stops. A refresh that finds the job
        attempt evicted ends the run (:class:`JobEvictedError`); one that reports a settled state
        is a cancel from another process, and the runner drains. A draining runner keeps
        heartbeating, so a resume elsewhere sees it alive. A refresh that fails is logged and
        retried next interval; the heartbeat never ends the run on its own."""
        while True:
            await anyio.sleep(self._settings.heartbeat_interval)
            try:
                async with self._database.transaction() as tx:
                    state = await execution.heartbeat(
                        tx, self._job_attempt.id, self._job_attempt.owner
                    )
            except Exception:
                # A missed heartbeat costs nothing by itself (staleness only informs); try again
                # next interval. A database that is really gone fails the loop's own transactions.
                logger.exception("heartbeat of job attempt %s failed", self._job_attempt.id)
                continue
            if state is None:
                self._evicted = True
                self._signal()
                return
            if state != "active":
                # Nothing unfinished is pending any more. The drain wakes the attempts that wait
                # on targets, so they look again, as they would have for a cancel committed in
                # this process.
                self._drain()
                self._signal()

    # ---- item tasks ----

    async def _run_workflow_item(self, item: StartInvocation) -> None:
        """One workflow item, from the queue to a closed attempt: start the attempt in a
        transaction of its own, and run it. Ends quietly when there was nothing to start after
        all."""
        scope = anyio.CancelScope()
        self._item_scopes[item] = scope
        try:
            with scope:
                async with self._database.transaction() as tx:
                    started = await execution.start_attempt(tx, self._job_attempt, item)
                # ``None``: something else is live, it finished meanwhile, or the lease is gone.
                if isinstance(started, Started):
                    await self._run_workflow_attempt(started)
        finally:
            self._item_scopes.pop(item, None)
            self._live.discard(item)
            self._signal()
            # The runner no longer holds the item (:meth:`holds`): whoever waits on its target
            # looks again, whether or not anything was started for it.
            self._database.wake(_topic(item))

    # ---- step items ----

    async def _start_queued_steps(self) -> None:
        """The start worker: start the queued step items in groups, as slots become free.

        A queued step item is only its key. This task takes as many keys from the queue as there
        are free slots, starts their step attempts in one transaction
        (:meth:`_serve_step_starts`), and then starts one item task for each key
        (:meth:`_run_step_item`). So no step attempt is marked as running before it can run, and
        a group is the keys whose slots became free while the group before was started.

        An item counts as live, and holds a slot, from the moment this task takes its key until
        its item task ends.

        The start transaction and the start of the item tasks are shielded from cancellation.
        A cancelled runner then cannot leave a ``running`` row that no task closes: each started
        attempt gets its item task, and :meth:`_run_step_attempt` abandons the row.
        """
        assert self._tg is not None
        tg = self._tg
        while True:
            free = self._max_steps - self._running_steps
            # An interrupt stops the starts at once. The scheduling loop drains the queue for it
            # later, and may be in a reconcile pass until then.
            if self._stopping or self._interrupts > 0 or free <= 0 or not self._step_queue:
                self._slot_or_step = anyio.Event()
                await self._slot_or_step.wait()
                continue
            # PERF: a queued step item has no task. A task for each queued item costs memory for
            # every step call of the job before the call can run: about 5 KB for each call (the
            # peak memory of a job of 10,000 step calls was 260 MB with the tasks and 208 MB
            # without). ``test_a_queued_step_has_no_task`` fails if a queued step gets a task.
            items = list(itertools.islice(self._step_queue, free))
            for item in items:
                del self._step_queue[item]
                self._live.add(item)
            self._running_steps += len(items)
            with anyio.CancelScope(shield=True):
                started = await self._serve_step_starts([item.cache_key for item in items])
                for item, each in zip(items, started, strict=True):
                    tg.start_soon(self._run_step_item, item, each)
            # A cancellation that came during the start shows here, before the next group.
            await anyio.lowlevel.checkpoint()

    async def _run_step_item(
        self, item: StartStep, started: StartedStep | None | Exception
    ) -> None:
        """One step item, after the start worker handled its key: run the started attempt, and
        then give the slot back.

        Args:
            item: The step item.
            started: What the start worker got for the item's key: the started attempt, ``None``
                if there was nothing to start (something else is live, the step finished
                meanwhile, or the lease is gone), or the exception that the start raised, which
                this task raises.
        """
        scope = anyio.CancelScope()
        self._item_scopes[item] = scope
        if self._interrupts > 1:
            # The second interrupt came while the start worker held the key: stop this task as
            # that interrupt stopped the others.
            scope.cancel()
        try:
            with scope:
                if isinstance(started, Exception):
                    raise started
                if started is not None:
                    await self._run_step_attempt(started)
        finally:
            self._item_scopes.pop(item, None)
            self._live.discard(item)
            self._running_steps -= 1
            self._slot_or_step.set()
            self._signal()
            # The runner no longer holds the item (:meth:`holds`): whoever waits on its target
            # looks again, whether or not anything was started for it.
            self._database.wake(_topic(item))

    async def _serve_step_starts(
        self, cache_keys: Sequence[str]
    ) -> Sequence[StartedStep | None | Exception]:
        """Start the step attempts of one group of keys in one transaction.

        If the transaction of a group raises, this method starts each key in a transaction of its
        own. One bad key then fails only its own item task.

        Args:
            cache_keys: The keys of the group.

        Returns:
            For each key, in order: what was started, ``None`` if there was nothing to start, or
            the exception that the start of that key raised.
        """
        # PERF: without the group, each step attempt starts in a transaction of its own: 8
        # statements, 2 more round trips for the transaction, and one turn at the job attempt's
        # row for each step call.
        # ``test_step_attempts_that_are_ready_at_the_same_moment_start_together`` counts the
        # transactions.
        try:
            async with self._database.transaction() as tx:
                started = await execution.start_step_attempts(tx, self._job_attempt, cache_keys)
        except Exception as error:
            if len(cache_keys) == 1:
                return [error]
            logger.warning(
                "job %s: a grouped start of %d steps failed; starting each alone",
                _short(self.job_id),
                len(cache_keys),
                exc_info=True,
            )
            return [await self._start_step_alone(cache_key) for cache_key in cache_keys]
        return [started[cache_key] for cache_key in cache_keys]

    async def _start_step_alone(self, cache_key: str) -> StartedStep | None | Exception:
        """Start one step attempt in a transaction of its own, after a grouped start failed.

        Returns:
            What was started, ``None`` if there was nothing to start, or the exception that the
            start raised.
        """
        try:
            async with self._database.transaction() as tx:
                started = await execution.start_step_attempts(tx, self._job_attempt, [cache_key])
        except Exception as error:
            return error
        return started[cache_key]

    # ---- completions ----

    def _queue_completion(self, attempt: StepAttempt, result: BoundID[Array[Any]]) -> bool:
        """Take the result of a step attempt, for the completion worker to record
        (:meth:`_write_queued_completions`). The worker tells the attempt what became of the
        result (:meth:`~fxtr.runner.postgres.attempts.StepAttempt.finish_completion`).

        Returns:
            ``False`` if the completion worker has stopped, so the runner does not take the
            result. The attempt then records its result itself.
        """
        if self._completions_stopped:
            return False
        self._completions.append((attempt, result))
        self._completion_queued.set()
        return True

    async def _write_queued_completions(self) -> None:
        """The completion worker: record the results that step attempts handed in, one group at
        a time.

        A group is the results that arrived while the group before was written. A result that
        arrives alone is written at once.

        The write of a group is shielded from cancellation, so a write for many step attempts is
        not undone because the runner was cancelled. When this task is cancelled, it also writes
        the results that still wait. The work of those step attempts is done, so their results
        are kept. That last write may take :data:`ATTEMPT_TEARDOWN_SECONDS`. An attempt whose
        result this task could not write in that time is told so, and its item task abandons
        it. A result that arrives after this task has ended is not taken
        (:meth:`_queue_completion`).
        """
        try:
            while True:
                if not self._completions:
                    self._completion_queued = anyio.Event()
                    await self._completion_queued.wait()
                    continue
                with anyio.CancelScope(shield=True):
                    await self._write_completion_group()
                # A cancellation that came during the write shows here, so that the next group
                # is written under the deadline below.
                await anyio.lowlevel.checkpoint()
        finally:
            with anyio.move_on_after(ATTEMPT_TEARDOWN_SECONDS, shield=True):
                while self._completions:
                    await self._write_completion_group()
            self._completions_stopped = True
            for attempt, result in self._completions:
                attempt.finish_completion(result, _completion_not_written())
            self._completions.clear()

    async def _write_completion_group(self) -> None:
        """Record the results that wait, as one group, and tell each attempt what became of its
        result. A step attempt holds its slot until its result is recorded, so a group is never
        larger than the step limit."""
        group = self._completions[: self._max_steps]
        del self._completions[: len(group)]
        errors: Sequence[Exception | None] = [_completion_not_written()] * len(group)
        try:
            errors = await self._serve_step_completions(group)
        finally:
            for (attempt, result), error in zip(group, errors, strict=True):
                attempt.finish_completion(result, error)

    async def _serve_step_completions(
        self, completions: Sequence[tuple[StepAttempt, BoundID[Array[Any]]]]
    ) -> Sequence[Exception | None]:
        """Write the completions of one group of step attempts together
        (:func:`~fxtr.runner.postgres.attempts.close_group_as_completed`).

        If the group's write raises, this method writes each completion alone, also when the
        group is one completion. A result is then lost only if a second write of it fails. The
        work is done, and it may have cost money.

        Args:
            completions: Each attempt of the group with its result array.

        Returns:
            For each attempt, in order: ``None`` if its completion is recorded, or the exception
            that says why not.
        """
        # PERF: without the group, each step attempt writes its completion in two transactions of
        # its own, and takes one turn at the job attempt's row.
        # ``test_step_attempts_that_finish_at_the_same_moment_complete_together`` counts the
        # writes.
        try:
            return await close_group_as_completed(self._database, completions)
        except Exception:
            logger.warning(
                "job %s: a grouped completion of %d steps failed; completing each alone",
                _short(self.job_id),
                len(completions),
                exc_info=True,
            )
            return [
                await self._close_as_completed_alone(attempt, result)
                for attempt, result in completions
            ]

    async def _close_as_completed_alone(
        self, attempt: StepAttempt, result: BoundID[Array[Any]]
    ) -> Exception | None:
        """Write one completion alone, after a grouped completion failed.

        Returns:
            ``None`` if the completion is recorded, or the exception that the write raised.
        """
        try:
            await attempt.close_as_completed(result)
        except Exception as error:
            return error
        return None

    # ---- attempts ----

    async def _run_workflow_attempt(self, started: Started) -> None:
        """Run one workflow attempt, from a freshly inserted ``running`` row to its outcome in the
        ledger.

        A workflow attempt is three cooperating tasks over one host-side
        :class:`~fxtr.runner.postgres.attempts.Attempt`: the *body* (the user's workflow function,
        run through the executor and the shared driver, which with verification on runs it a second
        time to verify its return), the *recorder* (commits what the body describes), and the
        *evaluator* (computes node values, expands run nodes into children and step requests,
        collects their results, and ends the attempt when its work is done). This
        task builds the attempt, seeding its view of the invocation's DAG from what the ledger
        already holds (a resumed invocation has nodes and values from earlier attempts; derived
        values and errors are recomputed by the evaluator's first pass), runs the other two in a
        task group with the body, and waits for the attempt to have ended, by the evaluator or by
        a failure anywhere. The body runs inside a cancel scope the attempt owns (``cancel_body``),
        so the host can stop it, on a determinism violation, say.

        Whatever ends the task group, the ``finally`` makes the outcome durable: it ends the
        attempt ``abandoned`` if it had not ended (the task was cancelled by an interrupt or an
        eviction) and closes its outcome if the ledger does not have it yet (a helper's own write
        was cancelled in flight), under a shield with a deadline. Nothing is flushed there: the
        recorder was a task of the group and has ended, and what it had committed is on record.
        """
        # Built before the first await: from here on the ``finally`` covers the running row.
        entities = PostgresEntityStorage(
            self._database,
            grouped_reads=self._grouped_entity_reads,
            shared_inputs_of_mapped_steps=self._shared_inputs_of_mapped_steps,
        )
        dag: Dag = {}
        body_scope = anyio.CancelScope()
        attempt = Attempt.create(
            started.attempt_id,
            started.invocation,
            dag,
            inputs=started.inputs,
            spawns=started.spawns,
            entities=entities,
            database=self._database,
            cancel_body=body_scope.cancel,
            on_change=self._attempt_changed,
        )
        logger.info("job %s: workflow %s started", _short(self.job_id), attempt.pathname)
        try:
            for record in started.nodes:
                value = None if record.value is None else await entities.load(record.value)
                dag[record.identity] = NodeState(
                    record.node, record.type, value=value, stored=record.value
                )
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(Recorder(attempt, self._database).run)
                tasks.start_soon(
                    Evaluator(
                        attempt,
                        self._database,
                        self,
                        poll_interval=self._settings.poll_interval,
                        reconcile_interval=self._settings.reconcile_interval,
                        shared_inputs_of_mapped_steps=self._shared_inputs_of_mapped_steps,
                    ).run
                )
                with body_scope:
                    await drive_workflow_attempt(
                        attempt,
                        self._execute,
                        run_id=attempt.id,
                        verify_determinism=self._verify_determinism,
                    )
                await attempt.wait_ended()
        finally:
            with anyio.CancelScope(shield=True), anyio.move_on_after(ATTEMPT_TEARDOWN_SECONDS):
                attempt.abandon("the runner stopped")
                await attempt.close()
            _log_end(_short(self.job_id), f"workflow {attempt.pathname}", attempt.outcome)

    async def _run_step_attempt(self, started: StartedStep) -> None:
        """Run one step attempt, from a freshly inserted ``running`` row to its outcome in the
        ledger.

        A step attempt is simpler than a workflow's: one run of the step function over the inputs
        in the request entity (loaded here), with a background task that flushes its ``ctx.log``
        lines. The run completes or fails the host-side
        :class:`~fxtr.runner.postgres.attempts.StepAttempt`; this task waits for it to end, and
        its ``finally`` is the same as a workflow attempt's: end it ``abandoned`` if it had not
        ended, close if the ledger does not have it yet, under a shield with a deadline. If the
        attempt handed in a result that the completion worker has not yet recorded, the
        ``finally`` first waits for the worker's word.
        """
        record = started.attempt
        assert record.cache_key is not None and record.request is not None
        entities = PostgresEntityStorage(
            self._database,
            grouped_reads=self._grouped_entity_reads,
            shared_inputs_of_mapped_steps=self._shared_inputs_of_mapped_steps,
        )
        attempt: StepAttempt | None = None
        try:
            # The running row exists from here; until the attempt object does, the ``finally``
            # abandons the row directly.
            logger.info(
                "job %s: step %s started (%s)%s",
                _short(self.job_id),
                record.cache_key,
                started.step_name,
                ", overwriting a different request's cached result" if started.overwrote else "",
            )
            try:
                request = await entities.load(record.request.bind_type(StepRequest))
            except UNREADABLE_REQUEST as exc:
                # The ledger's record of this call is unreadable, which no retry fixes. That is
                # this attempt's failure and nobody else's: the job's other work carries on. A
                # database that merely faltered raises something else, and the item task's
                # ``finally`` abandons the row for the runner to try again.
                await self._fail_row(record.id, AttemptError.from_exception(exc))
                return
            attempt = StepAttempt(
                id=record.id,
                cache_key=record.cache_key,
                assignment=StepAssignment(
                    attempt_id=record.id,
                    step_name=started.step_name,
                    cache_key=record.cache_key,
                    inputs=request.inputs,
                ),
                entities=entities,
                _database=self._database,
                _on_change=self._attempt_changed,
                _queue_completion=self._queue_completion,
            )
            async with anyio.create_task_group() as tasks:
                attempt.start_flusher(tasks)
                await self._execute(StepRun(attempt.id, attempt))
                await attempt.wait_ended()
        finally:
            with anyio.CancelScope(shield=True):
                if attempt is not None and attempt.completing:
                    # The completion worker has the result. Wait for its word, so that a result
                    # that is recorded is not also abandoned. The wait is outside the deadline
                    # below, so that the close always has its whole time. The worker tells
                    # every attempt before it ends, so the wait ends.
                    await attempt.wait_completion_written()
                with anyio.move_on_after(ATTEMPT_TEARDOWN_SECONDS):
                    if attempt is None:
                        await self._abandon_row(record.id)
                    else:
                        attempt.abandon("the runner stopped")
                        await attempt.close()
            _log_end(_short(self.job_id), f"step {record.cache_key}", attempt and attempt.outcome)

    async def _fail_row(self, attempt_id: AttemptID, error: AttemptError) -> None:
        """Close a step attempt's row as failed before the attempt object exists. Nothing to do
        if the ledger closed it already."""
        try:
            async with self._database.transaction() as tx:
                active = await execution.guard_step(tx, attempt_id, ending=True)
                await execution.close_step_attempt(tx, active, "failed", error=error)
        except StaleAttemptError:
            pass

    async def _abandon_row(self, attempt_id: AttemptID) -> None:
        """Close a step attempt's row as abandoned when there is no attempt object to close: its
        task was cancelled while reading the request, or reading it raised. Nothing to do if the
        ledger closed it already, which is what a row this task has already failed looks like."""
        try:
            async with self._database.transaction() as tx:
                active = await execution.guard_step(tx, attempt_id, ending=True)
                await execution.close_step_attempt(
                    tx, active, "abandoned", reason="the runner stopped"
                )
        except StaleAttemptError:
            pass

    def _attempt_changed(self, attempt: Attempt | StepAttempt) -> None:
        """An attempt has ended: the loop should re-check whether anything is left."""
        self._signal()


def _completion_not_written() -> RunnerError:
    """What a step attempt is told when the runner stopped before it recorded the attempt's
    result."""
    return RunnerError("the runner stopped before it recorded the step's result")


def _topic(item: WorkItem) -> str:
    """The wake topic of an item's target: the invocation's, or the cache key's."""
    if isinstance(item, StartStep):
        return execution.step_topic(item.cache_key)
    return execution.invocation_topic(item.invocation_id)


def _short(job_id: JobID) -> str:
    """A job's id in the attempt lines: its first eight hex digits, enough to tell apart the jobs
    one process runs (the client logs the full id when a job settles)."""
    return job_id.hex[:8]


def _log_end(job_id: str, what: str, outcome: Outcome | None) -> None:
    """The attempt-end line: how the attempt of ``what`` (``workflow <pathname>`` or ``step <cache
    key>``) ended, at INFO, or WARNING when it failed."""
    match outcome:
        case Completed():
            logger.info("job %s: %s completed", job_id, what)
        case Failed(error=error):
            logger.warning(
                "job %s: %s failed: %s: %s", job_id, what, error.type_name, error.message
            )
        case Interrupted(reason=reason):
            logger.info("job %s: %s interrupted: %s", job_id, what, reason)
        case Abandoned(reason=reason):
            logger.info("job %s: %s abandoned: %s", job_id, what, reason)
        case None:
            # The step's row was abandoned before its attempt object existed.
            logger.info("job %s: %s abandoned: the runner stopped", job_id, what)


async def run_job(
    database: Database,
    job_id: JobID,
    registry: FunctionRegistry = GLOBAL_REGISTRY,
    *,
    owner: str | None = None,
    limits: RunLimits = RunLimits(),
    settings: RunnerSettings = RunnerSettings(),
    verify_determinism: bool = True,
    code_version: BoundID[CodeVersion],
    take_over_after: timedelta | None = None,
    overwrite_cache_conflicts: bool = False,
) -> JobAttemptRecord:
    """Take a job and run it here until it settles: one
    :func:`~fxtr.runner.postgres.execution.resume` under ``owner`` (which creates the first job
    attempt, or the next one, taking a stale one over), then a :class:`JobRunner` over the
    in-process executor for ``registry``.

    Args:
        database: The runner's database.
        job_id: The job, as :meth:`~fxtr.runner.postgres.jobs.Jobs.create` created it.
        registry: The steps and workflows this process can run; the global registry (everything
            imported so far) by default.
        owner: The owner string to hold the lease under; defaults to :func:`default_owner`.
        limits: How much runs at once.
        settings: The clocks.
        verify_determinism: Whether returns are verified by a second run of the body.
        code_version: The code this process runs, recorded on the job attempt it creates. It must
            already be committed to the entity store; a write-behind store must be flushed first.
            It should describe ``registry``: the functions it locates are the ones that run.
        take_over_after: How long another process's lease on the job may have gone without a
            heartbeat before this one takes the job over instead of being refused.
        overwrite_cache_conflicts: If ``True``, the job attempt that this call creates overwrites
            cache conflicts with completed results (see
            :func:`~fxtr.runner.postgres.execution.resolve_step`).

    Returns:
        The job attempt, settled. For a job that has already succeeded, its last job attempt,
        settled ``succeeded`` (there is nothing to run).

    Raises:
        JobRunningElsewhereError: If another process holds a fresh lease on the job.
        JobEvictedError: If the lease was taken away while this runner held it.
    """
    async with database.transaction() as tx:
        resumed = await execution.resume(
            tx,
            job_id,
            owner=owner or default_owner(),
            code_version=code_version,
            take_over_after=take_over_after,
            overwrite_cache_conflicts=overwrite_cache_conflicts,
        )
    if isinstance(resumed, execution.AlreadyFinished):
        assert resumed.job_attempt is not None  # a result takes an attempt, which takes one
        return resumed.job_attempt
    job_attempt = resumed
    async with AsyncExitStack() as stack:
        if limits.workers > 1:
            pool = await stack.enter_async_context(WorkerPool(limits.workers, registry))
            execute = pool.executor()
        else:
            execute = in_process_executor(registry)
        runner = JobRunner(
            database,
            job_attempt,
            execute=execute,
            limits=limits,
            settings=settings,
            verify_determinism=verify_determinism,
        )
        return await runner.run()


__all__ = [
    "JobEvictedError",
    "JobRunner",
    "RunLimits",
    "RunnerSettings",
    "WorkSink",
    "default_owner",
    "run_job",
]
