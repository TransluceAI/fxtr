"""The host side of a worker pool: an executor that runs step attempts in worker processes.

A :class:`WorkerPool` is an async context manager. While it is entered, :meth:`WorkerPool.executor`
gives a :data:`~fxtr.runner.driver.RunExecutor` that sends each step run to a worker process and
runs each workflow run in this process, as :func:`~fxtr.runner.driver.in_process_executor` does.
Workflow bodies stay here: they are coordination, cheap and mostly waiting, and determinism
verification runs a body twice in the same place.

**Workers.** The pool starts its workers when the first step run arrives, all at once, so a job
whose steps are all cached starts none. Each worker is a new interpreter
(:mod:`fxtr.runner.worker_pool.process`) that imports the modules that define the registry's steps
(:func:`setup_for`), so module-level state (a client, a cache, a loaded model) is per worker. The
first runs wait until the first workers have all started, so they do not all go to the worker
that started first. They wait no longer than :data:`START_SPREAD` after the first worker is
ready: a worker whose import does not end must not hold back the others. The job's step limit
(:attr:`~fxtr.runner.postgres.runner.RunLimits.steps`) still bounds how many run at once in all.

**A run.** A run goes to the ready worker that runs the fewest attempts. The executor sends
:class:`~.frames.Assign` and waits for :class:`~.frames.Ended`. While it waits, a task per worker
reads the worker's frames in order and calls the run's session: a :class:`~.frames.Store` is
stored at once (in frame order, so a later request can refer to it), a :class:`~.frames.Log` or
:class:`~.frames.Preview` is passed on, and a :class:`~.frames.Request` is answered by a task of
its own (several steps wait on loads at once).

**Stopping a run.** If the executor is cancelled, it sends :class:`~.frames.Cancel` and returns at
once; frames that come later for the run are dropped. A worker can stop a step only when the
step awaits. Until the worker answers with :class:`~.frames.Ended`, the pool gives it no new
run: the run would wait behind the call that the worker is in.

**Failures.** The executor returns only when the attempt has an outcome.

- A store that the host refuses fails the attempt, and the pool stops the run in the worker.
- A preview that the host cannot read is dropped with a warning. A request whose argument the
  host cannot read gets the error as its reply, so the step fails as it does for any refused
  call.
- A worker that says an attempt has ended, when the attempt has no outcome, fails the attempt
  with :class:`WorkerReportError`.
- A worker that exits fails every attempt that it was running with :class:`WorkerExitedError`.
  An attempt whose outcome the host is recording at that moment keeps that outcome; if the
  record fails, the pool fails the attempt with what the record raised. The pool starts a new
  worker for later runs. A failed attempt is not run again in this job attempt; a resume runs
  it.
- The pool learns that a worker exited from its socket, which closes, or from the process.
  Something else can hold the socket open (a process that the worker started), so the pool
  closes the socket itself :data:`EXIT_DRAIN` after the process exits.
- A frame that the host cannot handle stops the worker, and fails its attempts with
  :class:`WorkerExitedError`, which says why.
- A worker that does not start fails every step run of the pool with :class:`WorkerSetupError`,
  and the pool starts no more workers. The error says which of three things happened: the
  process could not be started, it exited before it was ready (the error has its exit status),
  or it could not import the step modules (the error has the worker's traceback).

**Exit.** Leaving the pool sends :class:`~.frames.Shutdown` to every worker and waits up to
:data:`SHUTDOWN_TIMEOUT` for each to exit, then kills the ones that have not.
"""

from __future__ import annotations

import dataclasses
import logging
import signal
import socket
import subprocess
import sys
import traceback
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, Self, cast

import anyio
import anyio.abc
from anyio import AsyncContextManagerMixin
from anyio.abc import SocketStream

from fxtr.core import codec
from fxtr.experiment.registry import GLOBAL_REGISTRY, FunctionRegistry
from fxtr.experiment.steps import Step
from fxtr.runner.driver import RunExecutor
from fxtr.runner.session import (
    AttemptClosedError,
    AttemptError,
    AttemptID,
    RunSession,
    StepAssignment,
    StepRunSession,
)
from fxtr.runner.worker import run_assignment
from fxtr.runner.worker_pool import frames
from fxtr.runner.worker_pool.frames import SHUTDOWN_TIMEOUT

logger = logging.getLogger(__name__)

START_SPREAD = 5.0
"""How long, in seconds, the first runs wait for the other workers after the first worker is
ready. The workers start at the same moment and import the same modules, so they are ready at
almost the same moment. Measured on the judge benchmark (``benchmarks/mapped_step_scaling``) on a
14-core laptop: each worker was ready in 0.1 to 0.2 s, and the last was ready 0.008 s after the
first with 8 workers, and 0.08 s after with 28. 5 s leaves room for imports that take far longer.
After this time, the runs go to the workers that are ready."""

EXIT_DRAIN = 1.0
"""How long, in seconds, the pool reads the socket of a worker process after the process exits.
A process that exits leaves at most one socket buffer of frames, which the pool reads in a few
milliseconds. The socket then closes, unless another process holds it; this time bounds the wait
for that close."""


class WorkerExitedError(Exception):
    """The worker process that ran the step exited, or the host stopped it, before the step
    ended."""


class WorkerSetupError(Exception):
    """A worker process did not start: the process could not be started, it exited before it
    was ready, or it could not import the modules that define the steps."""


class WorkerReportError(Exception):
    """A worker process said that a step attempt had ended, and had reported neither a result
    nor an error for it."""


def setup_for(registry: FunctionRegistry) -> frames.Setup:
    """What a worker imports to run the steps of ``registry``: the modules that define them, and
    the file of ``__main__`` if a step is defined there."""
    modules: dict[str, None] = {}
    main_path = None
    for function in registry.unambiguous().values():
        if not isinstance(function, Step):
            continue
        module = function.body.__module__
        if module == "__main__":
            main_path = getattr(sys.modules["__main__"], "__file__", None)
        else:
            modules[module] = None
    return frames.Setup(sys_path=tuple(sys.path), modules=tuple(modules), main_path=main_path)


@dataclasses.dataclass(eq=False)
class _HostRun:
    """A step run that a worker runs.

    Attributes:
        session: The run's session.
        ended: Set when the executor can return: the worker does not run the attempt
            (:attr:`over`) and no report is in progress.
        over: Whether the worker has stopped running the attempt, or was told to, or is gone.
        reports: How many calls that give the attempt its outcome (``complete_step``, ``fail``,
            ``abandon``) are in progress for the worker.
        reported: Whether the attempt has an outcome: one of those calls returned, or the pool
            failed the attempt.
    """

    session: StepRunSession
    ended: anyio.Event = dataclasses.field(default_factory=anyio.Event)
    over: bool = False
    reports: int = 0
    reported: bool = False

    def settle(self) -> None:
        """Set :attr:`ended` if the worker does not run the attempt and no report is in
        progress."""
        if self.over and self.reports == 0:
            self.ended.set()


@dataclasses.dataclass(eq=False)
class _Worker:
    """The host's handle on one worker process.

    Attributes:
        runs: The attempts that the worker runs, and that the host has not told it to stop.
        stopping: The attempts that the host told the worker to stop, and that the worker has
            not yet answered with :class:`~.frames.Ended`.
        starting: Whether the worker has yet to say that it is ready or that its setup failed.
        ready: Whether the worker can run steps.
        exited: Whether the pool has finished with the worker.
        failure: Why the host stopped the worker; ``None`` if the worker exited by itself.
    """

    process: anyio.abc.Process
    stream: SocketStream
    sender: frames.FrameSender
    receiver: frames.FrameReceiver
    runs: dict[AttemptID, _HostRun] = dataclasses.field(default_factory=dict)
    stopping: set[AttemptID] = dataclasses.field(default_factory=set)
    starting: bool = True
    ready: bool = False
    exited: bool = False
    failure: str | None = None


class WorkerPool(AsyncContextManagerMixin):
    """Run step attempts in worker processes (see the module docstring).

    Args:
        size: How many worker processes run steps.
        registry: The steps and workflows that the pool can run. Workflows run in this process;
            the workers import the modules that define the steps.
    """

    def __init__(self, size: int, registry: FunctionRegistry = GLOBAL_REGISTRY) -> None:
        if size < 1:
            raise ValueError("a worker pool has at least one worker")
        self.size = size
        self.registry = registry
        self._workers: list[_Worker] = []
        self._starting = 0
        """How many workers the pool has begun to start and that are not yet ready, failed, or
        gone."""
        self._spread = False
        """Whether runs go to the workers that are ready. False while the first workers start."""
        self._spread_timer = False
        self._setup_error: str | None = None
        self._changed = anyio.Event()
        self._tg: anyio.abc.TaskGroup | None = None

    @asynccontextmanager
    async def __asynccontextmanager__(self) -> AsyncGenerator[Self]:
        unwrapped: BaseException | None = None
        try:
            async with anyio.create_task_group() as tg:
                self._tg = tg
                try:
                    yield self
                finally:
                    self._tg = None
                    with anyio.CancelScope(shield=True):
                        await self._shut_down()
                    tg.cancel_scope.cancel()
        except BaseExceptionGroup as group:
            # The pool's tasks never raise, so the group holds the block's own exception: hand
            # it back as itself.
            if len(group.exceptions) != 1:
                raise
            unwrapped = group.exceptions[0]
        if unwrapped is not None:
            raise unwrapped

    def executor(self) -> RunExecutor:
        """The executor that sends step runs to the workers and runs workflow runs here."""

        async def execute(run: RunSession) -> None:
            if isinstance(run.assignment, StepAssignment):
                await self._execute_step(cast(StepRunSession, run))
            else:
                await run_assignment(run, self.registry)

        return execute

    # -- runs --

    async def _execute_step(self, session: StepRunSession) -> None:
        worker = await self._worker_for_run()
        if worker is None:
            assert self._setup_error is not None
            await session.fail(AttemptError.from_exception(WorkerSetupError(self._setup_error)))
            return
        run = _HostRun(session)
        worker.runs[session.run_id] = run
        try:
            worker.sender.send(frames.Assign.of(session.assignment))
            await run.ended.wait()
        finally:
            if not run.over:
                self._stop_in_worker(worker, run)
        if not run.reported:
            await self._fail(
                run,
                WorkerReportError(
                    "The worker process ended this step attempt and reported neither a result"
                    " nor an error"
                ),
            )

    async def _fail(self, run: _HostRun, error: Exception) -> None:
        """Give an attempt the outcome ``failed``, from the host."""
        run.reported = True
        await run.session.fail(AttemptError.from_exception(error))

    def _stop_in_worker(self, worker: _Worker, run: _HostRun) -> None:
        """Tell a worker to stop running an attempt, and drop the attempt's later frames."""
        attempt_id = run.session.run_id
        if worker.runs.pop(attempt_id, None) is None:
            return
        run.over = True
        if not worker.exited:
            worker.stopping.add(attempt_id)
            worker.sender.send(frames.Cancel(attempt_id))
        run.settle()

    async def _worker_for_run(self) -> _Worker | None:
        """The ready worker that runs the fewest attempts; ``None`` if a worker did not start.
        A worker that has not yet stopped an attempt that the host told it to stop is passed
        over."""
        while True:
            if self._setup_error is not None:
                return None
            self._start_missing_workers()
            if self._spread:
                free = [w for w in self._workers if w.ready and not w.exited and not w.stopping]
                if free:
                    return min(free, key=lambda w: len(w.runs))
            await self._changed.wait()

    def _wake(self) -> None:
        """Wake the runs that wait for a worker."""
        self._changed.set()
        self._changed = anyio.Event()

    def _start_missing_workers(self) -> None:
        assert self._tg is not None, "the pool is not entered"
        alive = sum(1 for w in self._workers if not w.exited)
        for _ in range(self.size - alive - self._starting):
            self._starting += 1
            self._tg.start_soon(self._run_worker)

    def _end_start(self, worker: _Worker | None) -> None:
        """Count a worker as no longer starting; ``None`` is a process that could not be
        started. A second call for a worker does nothing."""
        if worker is not None:
            if not worker.starting:
                return
            worker.starting = False
        self._starting -= 1
        if self._starting == 0:
            self._spread = True
        self._wake()

    async def _spread_after_wait(self) -> None:
        """Let runs go to the workers that are ready, :data:`START_SPREAD` after the first is."""
        await anyio.sleep(START_SPREAD)
        self._spread = True
        self._wake()

    # -- one worker --

    async def _run_worker(self) -> None:
        """Start a worker, serve its frames until it exits, and then end its runs."""
        worker: _Worker | None = None
        try:
            try:
                worker = await self._start_worker()
            except Exception:
                # Not a task failure: the pool's tasks never raise.
                logger.exception("a worker process of the pool could not be started")
                self._setup_error = (
                    "A worker process could not be started:\n" + traceback.format_exc()
                )
                return
            try:
                await self._serve(worker)
            except Exception as exc:
                logger.exception("the pool could not handle a frame from a worker process")
                worker.failure = f"{type(exc).__name__}: {exc}"
        finally:
            if worker is not None:
                await self._worker_exited(worker)
            self._end_start(worker)
            self._wake()

    async def _start_worker(self) -> _Worker:
        """Start a worker process, and send it :class:`~.frames.Setup`."""
        parent, child = socket.socketpair()
        try:
            process = await anyio.open_process(
                [sys.executable, "-m", "fxtr.runner.worker_pool.process", str(child.fileno())],
                stdin=subprocess.DEVNULL,
                stdout=None,
                stderr=None,
                pass_fds=(child.fileno(),),
            )
        except BaseException:
            parent.close()
            raise
        finally:
            child.close()
        stream = await SocketStream.from_socket(parent)
        worker = _Worker(process, stream, frames.FrameSender(stream), frames.FrameReceiver(stream))
        self._workers.append(worker)
        assert self._tg is not None
        self._tg.start_soon(worker.sender.run)
        self._tg.start_soon(self._close_after_exit, worker)
        worker.sender.send(setup_for(self.registry))
        return worker

    async def _close_after_exit(self, worker: _Worker) -> None:
        """Close a worker's socket :data:`EXIT_DRAIN` after its process exits, so that
        :meth:`_serve` ends when something else holds the socket open."""
        await worker.process.wait()
        await anyio.sleep(EXIT_DRAIN)
        await worker.stream.aclose()

    async def _serve(self, worker: _Worker) -> None:
        """Handle a worker's frames until its socket closes, or until its setup has failed."""
        async for batch in worker.receiver.batches():
            for frame in batch:
                if not await self._handle(worker, frame):
                    return

    async def _handle(self, worker: _Worker, frame: Any) -> bool:
        """Handle one frame from a worker. Returns whether the worker sends more."""
        match frame:
            case frames.Store(attempt_id=attempt_id, cid=cid, encoded=encoded):
                if (run := worker.runs.get(attempt_id)) is not None:
                    await self._store(worker, run, cid, encoded)
            case frames.Request(attempt_id=attempt_id):
                assert self._tg is not None
                run = worker.runs.get(attempt_id)
                self._tg.start_soon(self._answer, worker, run, frame)
            case frames.Log(attempt_id=attempt_id, message=message):
                if (run := worker.runs.get(attempt_id)) is not None:
                    _one_way(run.session.log_message, message)
            case frames.Preview(attempt_id=attempt_id, value=packed):
                if (run := worker.runs.get(attempt_id)) is not None:
                    self._preview(run, packed)
            case frames.Ended(attempt_id=attempt_id):
                if (run := worker.runs.pop(attempt_id, None)) is not None:
                    run.over = True
                    run.settle()
                if attempt_id in worker.stopping:
                    worker.stopping.discard(attempt_id)
                    self._wake()
            case frames.Ready():
                worker.ready = True
                self._end_start(worker)
                if not self._spread and not self._spread_timer:
                    assert self._tg is not None
                    self._spread_timer = True
                    self._tg.start_soon(self._spread_after_wait)
            case frames.SetupFailed(traceback=text):
                self._setup_error = "A worker process could not import the step modules:\n" + text
                self._end_start(worker)
                return False  # it exits next
            case _:
                raise TypeError(f"unexpected frame from a worker: {frame!r}")
        return True

    def _preview(self, run: _HostRun, packed: bytes) -> None:
        """Pass a preview on to the attempt. A preview that the host cannot read is dropped with
        a warning, as the host drops one that it cannot write."""
        try:
            value = frames.unpack(packed)
        except Exception:
            logger.warning(
                "attempt %s: dropped a preview that the host could not read",
                run.session.run_id,
                exc_info=True,
            )
            return
        _one_way(run.session.preview_step, value)

    async def _store(self, worker: _Worker, run: _HostRun, cid: bytes, encoded: bytes) -> None:
        """Store an entity that the worker stored, or fail the attempt if the host refuses it."""
        try:
            stored = await run.session.store_raw_data(codec.decode(encoded))
            if stored.cid != cid:
                raise ValueError(
                    f"The worker's cid of a stored entity, {cid.hex()}, is not the host's,"
                    f" {stored.cid.hex()}"
                )
        except Exception as exc:
            await self._fail(run, exc)
            self._stop_in_worker(worker, run)

    async def _answer(self, worker: _Worker, run: _HostRun | None, request: frames.Request) -> None:
        """Call the session method of a request, and send the reply."""
        try:
            if run is None:
                if request.op in ("fail", "abandon"):
                    # As in process, reporting the end of an attempt that has ended does nothing.
                    worker.sender.send(frames.Reply(request.request_id))
                    return
                raise AttemptClosedError(f"Attempt {request.attempt_id} has ended")
            arg = frames.unpack(request.arg)
            if request.op == "load":
                value: Any = await run.session.load_raw_data(arg)
            else:
                value = await self._report(worker, run, request.op, arg)
            reply = frames.Reply(request.request_id, value)
        except Exception as exc:
            reply = frames.Reply(request.request_id, error=_portable(exc))
        try:
            worker.sender.send(reply)
        except Exception as exc:  # a value that does not pickle
            worker.sender.send(
                frames.Reply(request.request_id, error=RuntimeError(f"{reply!r:.500}: {exc}"))
            )

    async def _report(self, worker: _Worker, run: _HostRun, op: frames.RequestOp, arg: Any) -> None:
        """Call the session method that gives an attempt its outcome.

        The worker normally hears of a failure of this call in the reply, and then reports the
        attempt as failed. If the worker is gone, nobody does that, so this method fails the
        attempt with what the call raised.

        Raises:
            Exception: Whatever the session method raises.
        """
        run.reports += 1
        try:
            match op:
                case "complete":
                    await run.session.complete_step(arg)
                case "fail":
                    await run.session.fail(arg)
                case "abandon":
                    await run.session.abandon(arg)
                case "load":
                    raise AssertionError("a load is not a report")
            run.reported = True
        except Exception as exc:
            if worker.exited and not run.reported:
                await self._fail(run, exc)
            raise
        finally:
            run.reports -= 1
            run.settle()

    async def _worker_exited(self, worker: _Worker) -> None:
        """End the runs of a worker that has exited, whose socket closed, or that the host
        stops."""
        worker.exited = True
        worker.sender.close()
        with anyio.CancelScope(shield=True):
            await worker.stream.aclose()  # a worker that still runs reads the end, and exits
            with anyio.move_on_after(SHUTDOWN_TIMEOUT):
                await worker.process.wait()
            if worker.process.returncode is None:
                worker.process.kill()
                await worker.process.wait()
        if worker in self._workers:
            self._workers.remove(worker)
        if worker.failure is None:
            what = f"exited ({_exit(worker.process.returncode)})"
        else:
            what = (
                "was stopped, because the host could not handle a frame from it"
                f" ({worker.failure}),"
            )
        # A worker that is gone before it is ready would go the same way again, so a restart
        # would not end. Not so when the pool itself is closing.
        if worker.starting and self._setup_error is None and self._tg is not None:
            self._setup_error = (
                f"A worker process {what} before it had imported the step modules. If each"
                " worker loads something large at import, the machine may not have the memory"
                " for this many workers."
            )
            logger.error("%s", self._setup_error)
        worker.stopping.clear()
        runs = list(worker.runs.values())
        worker.runs.clear()
        if runs:
            error = WorkerExitedError(
                f"The worker process that ran this step {what} while it ran {len(runs)} step"
                " attempt(s)"
            )
            logger.error("%s", error)
            for run in runs:
                # A report in progress gives the attempt its outcome, or fails it (_report).
                if not run.reported and run.reports == 0:
                    await self._fail(run, error)
                run.over = True
                run.settle()

    async def _shut_down(self) -> None:
        for worker in list(self._workers):
            worker.sender.send(frames.Shutdown())
            worker.sender.close()
        for worker in list(self._workers):
            with anyio.move_on_after(SHUTDOWN_TIMEOUT):
                await worker.process.wait()
            if worker.process.returncode is None:
                worker.process.kill()
                await worker.process.wait()


def _portable(exc: Exception) -> Exception:
    """``exc`` if a worker can unpickle it; if not, a ``RuntimeError`` with its type and text.
    An exception class whose ``__init__`` takes other arguments than ``args`` pickles and does
    not unpickle, and a reply that a worker cannot read would end the worker."""
    try:
        frames.unpack(frames.pack(exc))
    except Exception:
        return RuntimeError(f"{type(exc).__name__}: {exc}")
    return exc


def _one_way(method: Any, arg: Any) -> None:
    """Call a one-way session method; a closed attempt drops the call."""
    try:
        method(arg)
    except AttemptClosedError:
        pass


def _exit(code: int | None) -> str:
    if code is not None and code < 0:
        try:
            return f"killed by {signal.Signals(-code).name}"
        except ValueError:
            pass
    return f"exit status {code}"


__all__ = [
    "EXIT_DRAIN",
    "SHUTDOWN_TIMEOUT",
    "START_SPREAD",
    "WorkerExitedError",
    "WorkerPool",
    "WorkerReportError",
    "WorkerSetupError",
    "setup_for",
]
