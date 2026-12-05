"""The worker process of a worker pool: it runs step attempts that the host assigns to it.

A :class:`~fxtr.runner.worker_pool.pool.WorkerPool` starts this module as
``python -m fxtr.runner.worker_pool.process FD``. ``FD`` is the worker's end of a socket pair. The
worker reads :class:`~.frames.Setup`, imports the modules that define the steps, and replies
:class:`~.frames.Ready` with the names of the steps it can run. It then runs each
:class:`~.frames.Assign` as a task, with :func:`~fxtr.runner.worker.run_assignment`, over a
:class:`WorkerStepSession`, and sends :class:`~.frames.Ended` when the task ends.

**The session.** A :class:`WorkerStepSession` is the step's run session in the worker. It sends
each call to the host:

- ``load_raw_data``, ``complete_step``, ``fail``, and ``abandon`` send a
  :class:`~.frames.Request` and wait for the :class:`~.frames.Reply`. An exception in the reply
  is raised in the step.
- ``store_raw_data`` checks and encodes the value (as an engine does, with
  :func:`~fxtr.storage.util.encode_for_store`), takes its cid, sends a :class:`~.frames.Store`, and
  returns the id at once. The host stores the value later, in the order of the frames, so a later
  request that refers to the id finds it.
- ``log_message`` sends a :class:`~.frames.Log`.
- ``preview_step`` keeps the latest preview. The worker builds it and sends it as a
  :class:`~.frames.Preview` at most once in :data:`PREVIEW_INTERVAL`. A step that completes drops
  the preview that waits; a step that fails sends it first.
- ``is_known`` answers from a table in the worker, with no frame. The table holds what the
  attempt's storage on the host knows: the ids of the step's inputs, the ids that the step loaded
  and their direct references, and the ids that the step stored.

**Cancellation.** A :class:`~.frames.Cancel` cancels the attempt's task. After that, a call of the
session raises :class:`~fxtr.runner.session.AttemptClosedError`. The worker answers every
``Cancel`` with :class:`~.frames.Ended`, when the task has ended.

**Signals and exit.** The worker ignores Ctrl-C: the terminal sends it to every process in the
foreground group, and the host decides what an interrupt stops. The worker exits when the host
sends :class:`~.frames.Shutdown` or closes the socket, and after it sends
:class:`~.frames.SetupFailed`. It cancels what it runs.

**The socket and the worker's children.** Only the worker uses its socket. The socket is not
inheritable, so a command that a step starts does not get it. A child that a step forks gets a
copy of every file descriptor, so the worker replaces the copy with ``/dev/null`` in the child
(:func:`keep_from_children`). Otherwise a child that outlives the worker would keep the socket
open, and a child could write to the host.

**The watchdog.** All the steps of a worker run on one event loop, so a step that is in a call
that does not await (a ``time.sleep``, a blocking request, a long computation) stops the whole
worker: its other steps wait, and it reads nothing from the host. The imports of the setup are
such a call too. A thread, :class:`Watchdog`, watches for the two things that the loop then
cannot do:

- It warns when the loop has not run for :data:`BLOCKED_WARNING`, with the call that the loop is
  in, and again each time that time has doubled.
- It ends the process when the host process is gone and the worker has not exited by itself
  after :data:`~.frames.SHUTDOWN_TIMEOUT`. A worker whose loop runs reads the end of the socket
  and exits at once.
"""

from __future__ import annotations

import dataclasses
import importlib
import itertools
import logging
import os
import runpy
import signal
import socket
import sys
import threading
import time
import traceback
from collections.abc import Callable
from typing import Any

import anyio
import anyio.abc
from anyio.abc import SocketStream

from fxtr.core.codec import iter_entity_ids
from fxtr.core.entity_data import EntityID, FxtrDataValue, StorableFxtrDataValue
from fxtr.entity_defns.array import Array
from fxtr.experiment.registry import GLOBAL_REGISTRY
from fxtr.experiment.steps import PreviewSource, build_preview
from fxtr.runner.session import AttemptClosedError, AttemptError, AttemptID, StepAssignment
from fxtr.runner.worker import run_assignment
from fxtr.runner.worker_pool import frames
from fxtr.storage.util import encode_for_store

logger = logging.getLogger(__name__)

PREVIEW_INTERVAL = 0.25
"""The least time, in seconds, between two previews that the worker sends for one attempt."""

BLOCKED_WARNING = 60.0
"""How long, in seconds, the worker's event loop stands still before the worker warns. A step
that computes for some seconds between two awaits is normal use of a worker, and so is an import
that loads a model. A minute without an await is long enough to be worth a line of log: the
worker's other steps wait all that time, and a job that seems to hang may hang here."""

WATCH_INTERVAL = 1.0
"""How often, in seconds, the watchdog looks at the event loop and at the host process."""

_NO_PREVIEW: Any = object()


@dataclasses.dataclass(eq=False)
class _Pending:
    """A request that waits for its reply."""

    done: anyio.Event = dataclasses.field(default_factory=anyio.Event)
    value: Any = None
    error: BaseException | None = None


class WorkerStepSession:
    """The run session of one step attempt in the worker (see the module docstring).

    Args:
        worker: The worker that runs the attempt.
        assignment: The attempt's assignment, from the host.
    """

    def __init__(self, worker: _Worker, assignment: StepAssignment) -> None:
        self._worker = worker
        self._assignment = assignment
        self._id = assignment.attempt_id
        self._known: set[bytes] = {ref.entity_id.cid for ref in assignment.inputs.values()}
        self._closed = False
        self._preview: Any = _NO_PREVIEW
        self._preview_waiting = False
        self._preview_sent_at = -float("inf")
        self.scope = anyio.CancelScope()

    @property
    def run_id(self) -> AttemptID:
        return self._id

    @property
    def assignment(self) -> StepAssignment:
        return self._assignment

    def close(self) -> None:
        """Refuse every later call, and cancel the attempt's task."""
        self._closed = True
        self._preview = _NO_PREVIEW
        self.scope.cancel()

    def _check_open(self) -> None:
        if self._closed:
            raise AttemptClosedError(f"Attempt {self._id} has ended")

    # -- one-way calls --

    def log_message(self, message: str) -> None:
        self._check_open()
        self._worker.sender.send(frames.Log(self._id, message))

    def preview_step(self, value: PreviewSource) -> None:
        self._check_open()
        self._preview = value
        if not self._preview_waiting:
            self._preview_waiting = True
            self._worker.tg.start_soon(self._send_preview_later)

    async def _send_preview_later(self) -> None:
        wait = self._preview_sent_at + PREVIEW_INTERVAL - anyio.current_time()
        if wait > 0:
            await anyio.sleep(wait)
        self._preview_waiting = False
        self._send_preview()

    def _send_preview(self) -> None:
        """Build the preview that waits and send it. A preview that cannot be built or sent is
        dropped with a warning, as the host drops one that it cannot write."""
        value, self._preview = self._preview, _NO_PREVIEW
        if value is _NO_PREVIEW or self._closed:
            return
        self._preview_sent_at = anyio.current_time()
        try:
            self._worker.sender.send(frames.Preview(self._id, frames.pack(build_preview(value))))
        except Exception:
            logger.warning("attempt %s: dropped a preview", self._id, exc_info=True)

    # -- storage --

    def is_known(self, entity_id: EntityID) -> bool:
        return entity_id.cid in self._known

    async def store_raw_data(self, data: StorableFxtrDataValue) -> EntityID:
        self._check_open()
        cid, entity = encode_for_store(data, self._known.__contains__)
        self._known.add(cid)
        self._worker.sender.send(frames.Store(self._id, cid, entity.encoded))
        # The host stores values at the database's pace. Without this wait, a step that stores in
        # a loop would hold every value here until it awaits something else.
        await self._worker.sender.wait_for_room()
        return EntityID(cid=cid)

    async def load_raw_data(self, entity_id: EntityID) -> FxtrDataValue:
        self._check_open()
        data = await self._request("load", entity_id)
        self._known.add(entity_id.cid)
        self._known.update(ref.cid for ref in iter_entity_ids(data))
        return data

    # -- reports --

    async def complete_step(self, result: Array[Any]) -> None:
        self._check_open()
        self._preview = _NO_PREVIEW  # the result takes the preview's place
        # Presentation (a schema's loaders) may not pickle; the array's content id, and what the
        # host stores, are the same without it.
        await self._request("complete", result.strip_presentation())
        self._closed = True

    async def fail(self, error: AttemptError) -> None:
        if self._closed:
            return
        self._send_preview()
        await self._request("fail", error)
        self._closed = True

    async def abandon(self, reason: str) -> None:
        if self._closed:
            return
        await self._request("abandon", reason)
        self._closed = True

    async def _request(self, op: frames.RequestOp, arg: Any) -> Any:
        return await self._worker.request(self._id, op, arg)


class _Worker:
    """The worker's state: its sender, its runs, and the requests that wait for replies."""

    def __init__(self, sender: frames.FrameSender, tg: anyio.abc.TaskGroup) -> None:
        self.sender = sender
        self.tg = tg
        self.runs: dict[AttemptID, WorkerStepSession] = {}
        self._requests: dict[int, _Pending] = {}
        self._request_ids = itertools.count()

    async def request(self, attempt_id: AttemptID, op: frames.RequestOp, arg: Any) -> Any:
        """Send a request for an attempt and return the value of its reply.

        Raises:
            BaseException: The exception in the reply.
            AttemptClosedError: If the host goes away before it replies.
        """
        request_id = next(self._request_ids)
        pending = self._requests[request_id] = _Pending()
        try:
            self.sender.send(frames.Request(request_id, attempt_id, op, frames.pack(arg)))
            await pending.done.wait()
        finally:
            self._requests.pop(request_id, None)
        if pending.error is not None:
            raise pending.error
        return pending.value

    def reply(self, frame: frames.Reply) -> None:
        pending = self._requests.pop(frame.request_id, None)
        if pending is not None:
            pending.value, pending.error = frame.value, frame.error
            pending.done.set()

    def host_gone(self) -> None:
        """Fail every request that waits, and cancel every run."""
        for pending in self._requests.values():
            pending.error = AttemptClosedError("The worker pool's host has gone away")
            pending.done.set()
        self._requests.clear()
        for session in list(self.runs.values()):
            session.close()

    def assign(self, assignment: StepAssignment) -> None:
        session = WorkerStepSession(self, assignment)
        self.runs[assignment.attempt_id] = session
        self.tg.start_soon(self._run, session)

    def cancel(self, attempt_id: AttemptID) -> None:
        """Stop an attempt. Its task sends ``Ended`` when it has ended; for an attempt that
        the worker does not run, this method sends it, so the host always gets its answer."""
        session = self.runs.get(attempt_id)
        if session is not None:
            session.close()
        else:
            self.sender.send(frames.Ended(attempt_id))

    async def _run(self, session: WorkerStepSession) -> None:
        try:
            with session.scope:
                await run_assignment(session, GLOBAL_REGISTRY)
        except Exception:
            # Only a report that failed gets here (run_assignment reports the step's own
            # errors). It must not end the worker's other runs: the host ends this attempt.
            logger.exception("attempt %s: the report of its end failed", session.run_id)
        finally:
            self.runs.pop(session.run_id, None)
            session.close()
        self.sender.send(frames.Ended(session.run_id))


def setup(frame: frames.Setup) -> frames.Ready | frames.SetupFailed:
    """Import what ``frame`` names, and say which steps the worker can run."""
    try:
        sys.path[:] = list(frame.sys_path)
        if frame.main_path is not None:
            # As multiprocessing does: the file runs under another name, so its
            # ``if __name__ == "__main__":`` block does not, and ``__main__`` names it.
            namespace = runpy.run_path(frame.main_path, run_name="__mp_main__")
            main = type(sys)("__mp_main__")
            main.__dict__.update(namespace)
            sys.modules["__mp_main__"] = sys.modules["__main__"] = main
        for module in frame.modules:
            importlib.import_module(module)
    except BaseException:
        return frames.SetupFailed(traceback.format_exc())
    return frames.Ready(frozenset(GLOBAL_REGISTRY.unambiguous()))


class Watchdog:
    """A thread that watches what the worker's event loop cannot (see "The watchdog" in the
    module docstring). Make it in the thread that runs the event loop.

    Args:
        parent: The id of the host process.
        blocked_warning: How long, in seconds, the loop stands still before the first warning.
        exit_after: How long, in seconds, the worker has to exit after the host is gone.
        interval: How often, in seconds, the thread looks.
        getppid: The id of the process's parent now.
        exit: Ends the process with a status.
    """

    def __init__(
        self,
        parent: int,
        *,
        blocked_warning: float = BLOCKED_WARNING,
        exit_after: float = frames.SHUTDOWN_TIMEOUT,
        interval: float = WATCH_INTERVAL,
        getppid: Callable[[], int] = os.getppid,
        exit: Callable[[int], Any] = os._exit,
    ) -> None:
        self._parent = parent
        self._blocked_warning = blocked_warning
        self._exit_after = exit_after
        self._interval = interval
        self._getppid = getppid
        self._exit = exit
        self._loop_thread = threading.get_ident()
        self.last_beat: float | None = None
        """When the loop last ran, on the clock of :func:`time.monotonic`; ``None`` while the
        watchdog does not watch the loop."""
        self._beat_scope: anyio.CancelScope | None = None
        self._stopped = False
        self._next_warning = blocked_warning
        self._host_gone_at: float | None = None

    def start(self) -> None:
        """Start the thread. It ends with the process."""
        threading.Thread(target=self._watch, name="fxtr-worker-watchdog", daemon=True).start()

    def _watch(self) -> None:
        while True:
            time.sleep(self._interval)
            self.check(time.monotonic())

    async def beat(self) -> None:
        """A task of the event loop: record that the loop runs, until :meth:`stop`. The
        watchdog watches the loop from the first record on."""
        if self._stopped:
            return
        with anyio.CancelScope() as self._beat_scope:
            while True:
                self.last_beat = time.monotonic()
                await anyio.sleep(self._interval)

    def stop(self) -> None:
        """End :meth:`beat`, and stop watching the loop."""
        self._stopped = True
        self.last_beat = None
        if self._beat_scope is not None:
            self._beat_scope.cancel()

    def check(self, now: float) -> None:
        """Look once at the host process and at the event loop.

        Args:
            now: The time of the look, on the clock of :func:`time.monotonic`.
        """
        if self._getppid() != self._parent:
            # A worker whose loop runs has read the end of its socket, and exits by itself.
            if self._host_gone_at is None:
                self._host_gone_at = now
            elif now - self._host_gone_at >= self._exit_after:
                logger.error(
                    "The host process is gone, and this worker process has not exited after"
                    " %.0f s: it is in a call that does not await, or its steps have not"
                    " stopped. The worker ends the process.",
                    now - self._host_gone_at,
                )
                self._exit(1)
            return
        beat = self.last_beat
        if beat is None or now - beat < self._blocked_warning:
            self._next_warning = self._blocked_warning
        elif now - beat >= self._next_warning:
            self._next_warning *= 2
            logger.warning(
                "This worker process has been in a call that does not await for %.0f s. Its"
                " steps wait for the call, and it cannot answer the host. The call:\n%s",
                now - beat,
                self._loop_stack(),
            )

    def _loop_stack(self) -> str:
        """The innermost frames of the thread that runs the event loop."""
        frame = sys._current_frames().get(self._loop_thread)  # pyright: ignore[reportPrivateUsage]
        return "".join(traceback.format_stack(frame, limit=8)) if frame is not None else ""


def keep_from_children(sock: socket.socket) -> None:
    """Keep the worker's socket from the processes that the worker starts (see "The socket and
    the worker's children" in the module docstring)."""
    sock.set_inheritable(False)
    fd = sock.fileno()

    def replace_in_child() -> None:
        # Not a close: the child's copy of the event loop still names this descriptor, and a
        # closed number would be given to the next file that the child opens.
        null = os.open(os.devnull, os.O_RDWR)
        os.dup2(null, fd, inheritable=False)
        os.close(null)

    os.register_at_fork(after_in_child=replace_in_child)


async def serve(sock: socket.socket, watchdog: Watchdog | None = None) -> None:
    """Serve the host at the other end of ``sock`` until it sends ``Shutdown`` or goes away.

    Args:
        sock: The worker's end of the socket pair.
        watchdog: Watches the event loop while the worker serves, if given.
    """
    stream = await SocketStream.from_socket(sock)
    sender = frames.FrameSender(stream)
    receiver = frames.FrameReceiver(stream)
    async with anyio.create_task_group() as tg:
        tg.start_soon(sender.run)
        if watchdog is not None:
            tg.start_soon(watchdog.beat)
        worker = _Worker(sender, tg)
        try:
            await _receive(receiver, worker)
        finally:
            if watchdog is not None:
                watchdog.stop()
            worker.host_gone()
            sender.close()


async def _receive(receiver: frames.FrameReceiver, worker: _Worker) -> None:
    async for batch in receiver.batches():
        for frame in batch:
            match frame:
                case frames.Reply():
                    worker.reply(frame)
                case frames.Assign():
                    worker.assign(frame.assignment())
                case frames.Cancel(attempt_id=attempt_id):
                    worker.cancel(attempt_id)
                case frames.Setup():
                    answer = setup(frame)
                    worker.sender.send(answer)
                    if isinstance(answer, frames.SetupFailed):
                        return
                case frames.Shutdown():
                    return
                case _:
                    raise TypeError(f"unexpected frame from the host: {frame!r}")


def main(argv: list[str], *, host_gone_timeout: float = frames.SHUTDOWN_TIMEOUT) -> None:
    """The worker's entry point.

    Args:
        argv: The process's arguments: ``argv[1]`` is the file descriptor of its socket.
        host_gone_timeout: How long, in seconds, the worker has to exit after the host process
            is gone, before the watchdog ends the process.
    """
    watchdog = Watchdog(os.getppid(), exit_after=host_gone_timeout)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    logging.basicConfig(level=logging.WARNING)
    sock = socket.socket(fileno=int(argv[1]))
    keep_from_children(sock)
    watchdog.start()
    anyio.run(serve, sock, watchdog)


if __name__ == "__main__":
    main(sys.argv)
