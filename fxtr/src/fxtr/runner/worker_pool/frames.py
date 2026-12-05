"""The frames that a worker pool and its worker processes send each other, and how they are sent.

A frame is a frozen dataclass. On the socket, each frame is a 4-byte big-endian length and then
the frame, pickled. Pickle is safe here: both ends are processes of the same user, connected by a
socket pair that no other process can open, and each end runs the same code. The worker keeps its
end from the processes that it starts (:mod:`fxtr.runner.worker_pool.process`).

**Payloads.** A frame holds only values that both ends can always unpickle. A value from a step
(a preview, the argument of a request) may be one that the host cannot unpickle: its class may
not import there, or its unpickling may raise. The worker pickles such a value by itself
(:func:`pack`), and the frame carries the bytes. The host unpickles them (:func:`unpack`) where it
handles the frame, so a value that it cannot read fails that preview or that request, and the
host still reads the frame and every frame after it.

A sender batches the frames that it has queued into one write (:class:`FrameSender`), so a burst
of small frames costs one system call. A caller that sends much data waits for the sender to write
it (:meth:`FrameSender.wait_for_room`), so the frames that wait in memory stay near
:data:`HIGH_WATER` bytes. A receiver reads what the socket has and decodes every
whole frame in it (:class:`FrameReceiver`).

**Host to worker:** :class:`Setup` (the first frame), :class:`Assign`, :class:`Reply`,
:class:`Cancel`, and :class:`Shutdown`.

**Worker to host:** :class:`Ready` or :class:`SetupFailed` (the answer to ``Setup``),
:class:`Request`, :class:`Store`, :class:`Log`, :class:`Preview`, and :class:`Ended`.
"""

from __future__ import annotations

import dataclasses
import io
import pickle
import struct
import sys
from collections.abc import AsyncIterator, Iterator
from typing import Any, Literal

import anyio
import anyio.abc
from frozendict import frozendict

from fxtr.core.entity_data import EntityID
from fxtr.entity_defns.array import Array
from fxtr.runner.session import AttemptID, StepAssignment

_LENGTH = struct.Struct(">I")
_READ_SIZE = 1 << 16
_CLOSED = (anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError, OSError)
"""How a socket that the other end closed, or that broke, shows itself."""

HIGH_WATER = 4 << 20
"""How many bytes of frames a sender holds before :meth:`FrameSender.wait_for_room` waits.

A worker's steps can store values faster than the host writes them to the database. This bound
keeps that backlog small. Measured with a step that stores 1 GB in values of 2.5 MB, on two
workers: the host's writes set the pace, and the step took the same time (11 s) with a mark of
1 MiB, 4 MiB, 64 MiB, or none. The worker's peak memory was 260 MB at 4 MiB and 1.8 GB with no
mark. 4 MiB is four times the smallest mark that cost no time."""

SHUTDOWN_TIMEOUT = 10.0
"""How long, in seconds, a worker process has to exit before it is killed. The time starts when
the host tells the worker to exit, or when the worker's host is gone."""

# ---- host to worker ----


@dataclasses.dataclass(frozen=True, slots=True)
class Setup:
    """What the worker imports before it reports :class:`Ready`.

    Attributes:
        sys_path: The host's ``sys.path``, which the worker uses in place of its own.
        modules: The modules that define the steps, imported in this order.
        main_path: The file of the host's ``__main__`` module, if a step is defined there. The
            worker runs it as ``__mp_main__``, as :mod:`multiprocessing` does, so the file's
            ``if __name__ == "__main__":`` block does not run.
    """

    sys_path: tuple[str, ...]
    modules: tuple[str, ...]
    main_path: str | None


@dataclasses.dataclass(frozen=True, slots=True)
class Assign:
    """Run a step attempt. The worker answers with :class:`Ended` when the run has ended.

    The fields are those of the attempt's :class:`~fxtr.runner.session.StepAssignment`, but each
    input is its array's cid: a bound id's loader may not pickle, and every input is an array.
    """

    attempt_id: AttemptID
    step_name: str
    cache_key: str
    inputs: dict[str, bytes]

    @classmethod
    def of(cls, assignment: StepAssignment) -> Assign:
        """The frame that assigns ``assignment``."""
        return cls(
            assignment.attempt_id,
            assignment.step_name,
            assignment.cache_key,
            {name: ref.entity_id.cid for name, ref in assignment.inputs.items()},
        )

    def assignment(self) -> StepAssignment:
        """The assignment that this frame carries, with each input bound to an array."""
        return StepAssignment(
            attempt_id=self.attempt_id,
            step_name=self.step_name,
            cache_key=self.cache_key,
            inputs=frozendict(
                {name: EntityID(cid=cid).bind_type(Array) for name, cid in self.inputs.items()}
            ),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class Reply:
    """The answer to a :class:`Request`: its value, or the exception that the host raised."""

    request_id: int
    value: Any = None
    error: BaseException | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class Cancel:
    """Stop running an attempt. The host has already ended it, or no longer waits for it. The
    worker answers with :class:`Ended`, also for an attempt that it does not run."""

    attempt_id: AttemptID


@dataclasses.dataclass(frozen=True, slots=True)
class Shutdown:
    """Exit. The host sends this frame only when the worker runs nothing."""


# ---- worker to host ----


@dataclasses.dataclass(frozen=True, slots=True)
class Ready:
    """The worker has imported the modules of :class:`Setup` and can run the steps named here."""

    step_names: frozenset[str]


@dataclasses.dataclass(frozen=True, slots=True)
class SetupFailed:
    """The worker could not import the modules of :class:`Setup`; ``traceback`` says why."""

    traceback: str


type RequestOp = Literal["load", "complete", "fail", "abandon"]


@dataclasses.dataclass(frozen=True, slots=True)
class Request:
    """A call of the attempt's run session that the worker waits for.

    Attributes:
        request_id: The id that the :class:`Reply` carries back.
        attempt_id: The attempt whose session the host calls.
        op: The session method: ``load`` is ``load_raw_data(arg)``, ``complete`` is
            ``complete_step(arg)``, ``fail`` is ``fail(arg)``, and ``abandon`` is
            ``abandon(arg)``.
        arg: The method's one argument, packed (:func:`pack`).
    """

    request_id: int
    attempt_id: AttemptID
    op: RequestOp
    arg: bytes


@dataclasses.dataclass(frozen=True, slots=True)
class Store:
    """Store an entity for an attempt, with no reply.

    The worker has checked the value, encoded it, and taken its cid, so it can use the id at
    once. The host stores the value and checks that its cid is ``cid``.
    """

    attempt_id: AttemptID
    cid: bytes
    encoded: bytes


@dataclasses.dataclass(frozen=True, slots=True)
class Log:
    """A log line of an attempt."""

    attempt_id: AttemptID
    message: str


@dataclasses.dataclass(frozen=True, slots=True)
class Preview:
    """The latest preview of an attempt, already built (see
    :func:`~fxtr.experiment.steps.build_preview`) and packed (:func:`pack`)."""

    attempt_id: AttemptID
    value: bytes


@dataclasses.dataclass(frozen=True, slots=True)
class Ended:
    """The worker does not run an attempt: the step returned or raised, and the worker has the
    host's reply to its last report, or the host sent :class:`Cancel`."""

    attempt_id: AttemptID


type HostFrame = Setup | Assign | Reply | Cancel | Shutdown
type WorkerFrame = Ready | SetupFailed | Request | Store | Log | Preview | Ended


def pack(value: object) -> bytes:
    """Pickle a value that a frame carries as bytes (see "Payloads" in the module docstring).

    Raises:
        pickle.PicklingError: If the value cannot be pickled.
    """
    return pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)


class _Unpickler(pickle.Unpickler):
    """Unpickle what a worker packed. A worker runs the host's ``__main__`` file under the name
    ``__mp_main__`` (:class:`Setup`), so it pickles a class of that file under that name. Where
    no module has that name, the class is the one in ``__main__``."""

    def find_class(self, module_name: str, global_name: str, /) -> Any:
        if module_name == "__mp_main__" and module_name not in sys.modules:
            module_name = "__main__"
        return super().find_class(module_name, global_name)


def unpack(data: bytes) -> Any:
    """The value that :func:`pack` pickled.

    Raises:
        Exception: Whatever the unpickling raises: this process cannot read the value.
    """
    return _Unpickler(io.BytesIO(data)).load()


def encode(frame: object) -> bytes:
    """One frame as it goes on the socket: its length, then the frame pickled.

    Raises:
        pickle.PicklingError: If the frame holds something that cannot be pickled.
    """
    data = pickle.dumps(frame, protocol=pickle.HIGHEST_PROTOCOL)
    return _LENGTH.pack(len(data)) + data


class FrameSender:
    """Write frames to a socket from a queue, so that a synchronous call can send a frame.

    :meth:`send` queues one frame and returns. :meth:`run`, a task, writes everything that is
    queued in one write, waits for more, and returns when :meth:`close` is called and the queue
    is empty, or when the socket breaks. :meth:`wait_for_room` waits while the sender holds more
    than ``high_water`` bytes.

    Args:
        stream: The socket.
        high_water: How many bytes the sender holds before :meth:`wait_for_room` waits.
    """

    def __init__(self, stream: anyio.abc.ByteSendStream, high_water: int = HIGH_WATER) -> None:
        self._stream = stream
        self._queue: list[bytes] = []
        self._wake = anyio.Event()
        self._closed = False
        self.broken = False
        self._high_water = high_water
        self._held = 0
        """The bytes in the queue, and in the write that runs."""
        self._room = anyio.Event()
        self._room.set()

    def send(self, frame: object) -> None:
        """Queue ``frame`` for the socket. A frame sent after :meth:`close` is dropped.

        Raises:
            pickle.PicklingError: If the frame cannot be pickled.
        """
        if self._closed:
            return
        data = encode(frame)
        self._queue.append(data)
        self._held += len(data)
        if self._held > self._high_water and self._room.is_set():
            self._room = anyio.Event()  # set again when the writes bring it under the mark
        self._wake.set()

    async def wait_for_room(self) -> None:
        """Wait until the sender holds no more than ``high_water`` bytes.

        It returns at once if the sender has room, or if the socket broke. It does not wait for
        a sender that is closed and still writes: that sender writes what it holds and stops.
        """
        while self._held > self._high_water and not self.broken:
            await self._room.wait()

    def close(self) -> None:
        """Stop :meth:`run` once it has written what is queued."""
        self._closed = True
        self._wake.set()

    async def run(self) -> None:
        """Write queued frames until :meth:`close`, or until the socket breaks."""
        try:
            while True:
                await self._wake.wait()
                self._wake = anyio.Event()
                if self._queue:
                    data, self._queue = b"".join(self._queue), []
                    await self._stream.send(data)
                    self._held -= len(data)
                    if self._held <= self._high_water:
                        self._room.set()
                if self._closed and not self._queue:
                    return
        except _CLOSED:
            self.broken = True
            self._closed = True
            self._room.set()


class FrameReceiver:
    """Read frames from a socket.

    :meth:`batches` yields the frames in the order they were sent. It ends when the other end
    closes the socket, when the socket breaks, or when this end closes the socket.
    """

    def __init__(self, stream: anyio.abc.ByteReceiveStream) -> None:
        self._stream = stream
        self._buffer = bytearray()

    async def batches(self) -> AsyncIterator[list[Any]]:
        """Yield lists of frames, one list for each read from the socket.

        Raises:
            Exception: Whatever the unpickling of a frame raises. The bytes on the socket are
                not frames of this module, and the receiver cannot read on.
        """
        while True:
            try:
                chunk = await self._stream.receive(_READ_SIZE)
            except _CLOSED:
                return
            self._buffer += chunk
            yield list(self._decode())

    def _decode(self) -> Iterator[Any]:
        buffer = self._buffer
        start = 0
        while len(buffer) - start >= 4:
            (size,) = _LENGTH.unpack_from(buffer, start)
            end = start + 4 + size
            if len(buffer) < end:
                break
            yield pickle.loads(buffer[start + 4 : end])
            start = end
        del buffer[:start]
