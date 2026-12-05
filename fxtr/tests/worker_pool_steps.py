"""Steps and workflows for the worker pool's tests (``test_runner_worker_pool.py``).

They are defined in a module of their own, at the top level, because a worker process imports the
modules that define the steps it runs. Each step is a small probe: it says which process ran it,
stores and loads entities, logs and previews, raises, ends its process, or waits.

A worker process inherits the host's environment, so a test that sets :data:`FAIL_IMPORT_ENV`
after the host imported this module, and before the pool starts its workers, makes their import
of it fail.
"""

from __future__ import annotations

import dataclasses
import os
import signal
import stat
import subprocess
import sys
import time
from typing import Any

import anyio

from fxtr.core.entities import BoundID
from fxtr.entity_defns.array import Array, ArrayType
from fxtr.entity_defns.dataclass_entity import DataclassEntity
from fxtr.entity_defns.partial import Partial
from fxtr.experiment.handles import ArrayHandle
from fxtr.experiment.steps import StepContext, step
from fxtr.experiment.workflows import WorkflowContext, workflow

FAIL_IMPORT_ENV = "FXTR_TEST_WORKER_POOL_FAIL_IMPORT"
"""If this variable is set in a worker process, importing this module there raises."""

if os.environ.get(FAIL_IMPORT_ENV):
    raise RuntimeError(f"this module refuses to import while {FAIL_IMPORT_ENV} is set")

KILL_IMPORT_ENV = "FXTR_TEST_WORKER_POOL_KILL_IMPORT"
"""If this variable is set in a worker process, importing this module there kills the process."""

if os.environ.get(KILL_IMPORT_ENV):
    os.kill(os.getpid(), signal.SIGKILL)

STICK_IMPORT_ENV = "FXTR_TEST_WORKER_POOL_STICK_IMPORT"
"""A path. The first worker process that imports this module creates the file and goes on. Every
later one finds the file, and its import never returns."""

if _stick_path := os.environ.get(STICK_IMPORT_ENV):
    try:
        os.close(os.open(_stick_path, os.O_CREAT | os.O_EXCL))
    except FileExistsError:
        time.sleep(3600)

IDS_TYPE = ArrayType.of(("[id: int]", int))
CRASH = 13
"""The value at which :func:`crash_at` ends its process."""


@dataclasses.dataclass(frozen=True, kw_only=True)
class Note(DataclassEntity, fxtr_type="test.fxtr.worker_pool.note"):
    """An entity that a step stores."""

    text: str


def ids(n: int) -> Array[int]:
    """The array ``[id: int]`` with ``i`` at each key ``i`` below ``n``."""
    return Array.from_items([((i,), i) for i in range(n)], IDS_TYPE)


@step(inputs={"x": int}, output=int)
async def process_id(context: StepContext, x: int) -> int:
    """The id of the process that runs the step. It waits a moment, so the runs overlap."""
    await anyio.sleep(0.05)
    return os.getpid()


@workflow(inputs={"ids": IDS_TYPE}, output=IDS_TYPE)
async def process_ids(context: WorkflowContext, ids: ArrayHandle[int]) -> ArrayHandle[int]:
    return context.run_step("pid", process_id, {"x": ids}, map_over=["id"])


@step(inputs={"x": int}, output=str)
async def store_and_load(context: StepContext, x: int) -> str:
    """Store a note, store a second note that refers to the first, and load both back."""
    first = await context.store(Note(text=f"note {x}"))
    assert context.is_known(first.entity_id)
    second_id = await context.store_raw_data(
        {"$type": "test.fxtr.worker_pool.pair", "first": first.entity_id}
    )
    pair = await context.load_raw_data(second_id)
    loaded = await context.load(first)
    assert isinstance(pair, dict) and pair["first"] == first.entity_id
    return loaded.text


@workflow(inputs={"ids": IDS_TYPE}, output=ArrayType.of(("[id: int]", str)))
async def store_and_load_each(context: WorkflowContext, ids: ArrayHandle[int]) -> ArrayHandle[str]:
    return context.run_step("notes", store_and_load, {"x": ids}, map_over=["id"])


@step(inputs={"x": int}, output=BoundID[Note])
async def make_note(context: StepContext, x: int) -> Note:
    """Return an entity, which the step stores and whose id is the result."""
    return Note(text=f"made {x}")


@workflow(inputs={"x": int}, output=BoundID[Note])
async def make_one_note(context: WorkflowContext, x: ArrayHandle[int]) -> ArrayHandle[Any]:
    return context.run_step("note", make_note, {"x": x})


BLOB_COUNT = 8
"""How many values of 1 MiB :func:`store_blobs` stores: more in all than the frame sender's
high-water mark, :data:`~fxtr.runner.worker_pool.frames.HIGH_WATER`."""


@step(inputs={"x": int}, output=int)
async def store_blobs(context: StepContext, x: int) -> int:
    """Store :data:`BLOB_COUNT` distinct values of 1 MiB in a loop, and load the last one back."""
    blob = os.urandom(1 << 20)
    stored = [
        await context.store_raw_data({"$type": "test.fxtr.worker_pool.blob", "i": i, "blob": blob})
        for i in range(BLOB_COUNT)
    ]
    loaded = await context.load_raw_data(stored[-1])
    assert isinstance(loaded, dict) and loaded["i"] == BLOB_COUNT - 1
    return BLOB_COUNT


@workflow(inputs={"x": int}, output=int)
async def store_blobs_once(context: WorkflowContext, x: ArrayHandle[int]) -> ArrayHandle[int]:
    return context.run_step("blobs", store_blobs, {"x": x})


@step(inputs={"x": int}, output=int)
async def log_preview_and_fail(context: StepContext, x: int) -> int:
    """Log two lines, publish a preview built by a function, and raise."""
    context.log(f"first line of {x}")
    context.log(f"second line of {x}")
    context.preview(lambda: Partial(Note, text=f"preview of {x}"))
    await anyio.sleep(0.3)  # longer than the worker's preview interval
    raise ValueError(f"step {x} gave up")


@workflow(inputs={"x": int}, output=int)
async def log_preview_and_fail_once(
    context: WorkflowContext, x: ArrayHandle[int]
) -> ArrayHandle[int]:
    return context.run_step("fails", log_preview_and_fail, {"x": x})


@step(inputs={"x": int}, output=int)
async def crash_at(context: StepContext, x: int) -> int:
    """End the process at once at :data:`CRASH`; double ``x`` elsewhere, after a wait long enough
    for the crash to happen while the other runs are still running."""
    if x == CRASH:
        await anyio.sleep(0.2)
        os._exit(3)
    await anyio.sleep(1.0)
    return 2 * x


@workflow(inputs={"ids": IDS_TYPE}, output=IDS_TYPE)
async def crash_one(context: WorkflowContext, ids: ArrayHandle[int]) -> ArrayHandle[int]:
    return context.run_step("crash", crash_at, {"x": ids}, map_over=["id"])


@step(inputs={"x": int}, output=int)
async def wait_long(context: StepContext, x: int) -> int:
    """Wait far longer than a test runs."""
    await anyio.sleep(3600)
    return x


@workflow(inputs={"ids": IDS_TYPE}, output=IDS_TYPE)
async def wait_long_each(context: WorkflowContext, ids: ArrayHandle[int]) -> ArrayHandle[int]:
    return context.run_step("wait", wait_long, {"x": ids}, map_over=["id"])


@step(inputs={"x": int}, output=int)
async def double_slowly(context: StepContext, x: int) -> int:
    """Double ``x`` after a second."""
    await anyio.sleep(1.0)
    return 2 * x


@workflow(inputs={"ids": IDS_TYPE}, output=IDS_TYPE)
async def double_each_slowly(context: WorkflowContext, ids: ArrayHandle[int]) -> ArrayHandle[int]:
    return context.run_step("double", double_slowly, {"x": ids}, map_over=["id"])


# ---- probes with no inputs, for a pool with no database ----

HOLD = 15.0
"""How long, in seconds, a process that outlives its worker holds what it holds."""

BLOCK = 4.0
"""How long, in seconds, :func:`block` stays in a call that does not await."""


def worker_socket() -> int:
    """The file descriptor of the worker process's socket to the host (the worker's argument)."""
    return int(sys.argv[1])


@step(inputs={}, output=int)
async def own_pid(context: StepContext) -> int:
    """The id of the process that runs the step."""
    return os.getpid()


@step(inputs={}, output=int)
async def fork_and_exit(context: StepContext) -> int:
    """Fork a child that outlives the worker, as a fork-based process pool does, and end the
    worker."""
    if os.fork() == 0:
        time.sleep(HOLD)
        os._exit(0)
    os._exit(3)


@step(inputs={}, output=int)
async def hand_the_socket_on_and_exit(context: StepContext) -> int:
    """Start a command that holds the worker's socket and outlives the worker, and end the
    worker."""
    subprocess.Popen(["sleep", str(HOLD)], pass_fds=[worker_socket()])
    os._exit(3)


@step(inputs={}, output=int)
async def socket_in_children(context: StepContext) -> int:
    """Say which children of the worker can use the worker's socket: 1 for a command started with
    ``close_fds=False``, plus 2 for a forked child. 0 if neither can."""
    fd = worker_socket()
    command = subprocess.run(
        [sys.executable, "-c", f"import os; os.fstat({fd})"],
        close_fds=False,
        stderr=subprocess.DEVNULL,
    )
    pid = os.fork()
    if pid == 0:
        os._exit(1 if stat.S_ISSOCK(os.fstat(fd).st_mode) else 0)
    _, status = os.waitpid(pid, 0)
    return (1 if command.returncode == 0 else 0) + (2 if os.waitstatus_to_exitcode(status) else 0)


def _load_unreadable(pid: int) -> Unreadable:
    if os.getpid() != pid:
        raise RuntimeError("only the process that made this value can read it")
    return Unreadable()


class Unreadable:
    """A value that pickles, and that only the process that pickled it can unpickle."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_load_unreadable, (os.getpid(),))


@step(inputs={}, output=int)
async def preview_unreadable(context: StepContext) -> int:
    """Publish a preview that the host cannot read, wait until the worker has sent it, and return
    the worker's process id."""
    context.preview(Partial(Note, text=Unreadable()))
    await anyio.sleep(0.5)
    return os.getpid()


@step(inputs={}, output=int)
async def end_early(context: StepContext) -> int:
    """Send the host the frame that says this attempt has ended, before the step reports
    anything."""
    from fxtr.runner.worker_pool import frames

    session: Any = context._session  # pyright: ignore[reportAttributeAccessIssue]
    session._worker.sender.send(frames.Ended(session.run_id))
    await anyio.sleep(0.5)
    return 1


@step(inputs={}, output=int)
async def send_unreadable_frame(context: StepContext) -> int:
    """Send the host a frame that it cannot unpickle, and wait."""
    session: Any = context._session  # pyright: ignore[reportAttributeAccessIssue]
    session._worker.sender.send(Unreadable())
    await anyio.sleep(HOLD)
    return 1


@step(inputs={}, output=int)
async def request_unreadable(context: StepContext) -> int:
    """Send the host a request whose argument it cannot unpickle."""
    session: Any = context._session  # pyright: ignore[reportAttributeAccessIssue]
    await session._worker.request(session.run_id, "load", Unreadable())
    return 1


@step(inputs={}, output=int)
async def block(context: StepContext) -> int:
    """Log a line, and then stay in a call that does not await for :data:`BLOCK` seconds."""
    context.log("blocking")
    await anyio.sleep(0.1)  # the worker writes the log line
    time.sleep(BLOCK)
    return os.getpid()


@step(inputs={}, output=int)
async def wait_slowly(context: StepContext) -> int:
    """Return after half a second."""
    await anyio.sleep(0.5)
    return os.getpid()


PROBES: tuple[Any, ...] = (
    own_pid,
    fork_and_exit,
    hand_the_socket_on_and_exit,
    socket_in_children,
    preview_unreadable,
    send_unreadable_frame,
    request_unreadable,
    end_early,
    block,
    wait_slowly,
)
"""The probes with no inputs."""

STEPS: tuple[Any, ...] = (
    double_slowly,
    double_each_slowly,
    process_id,
    process_ids,
    store_and_load,
    store_and_load_each,
    make_note,
    make_one_note,
    store_blobs,
    store_blobs_once,
    log_preview_and_fail,
    log_preview_and_fail_once,
    crash_at,
    crash_one,
    wait_long,
    wait_long_each,
)
"""Every step and workflow of this module, for a client's registry."""
