"""The worker pool when something goes wrong: a pool with real worker processes and no database.

Each test enters a :class:`~fxtr.runner.worker_pool.pool.WorkerPool` and executes probes from
``worker_pool_steps.py`` over a :class:`Session`, a step run session that records what the pool
tells it. A probe takes no inputs, so the session needs no storage.
"""

from __future__ import annotations

import json
import logging
import os
import pickle
import signal
import subprocess
import sys
import textwrap
import threading
import time
import types
from pathlib import Path
from typing import Any

import anyio
import pytest
from frozendict import frozendict
from worker_pool_steps import (
    BLOCK,
    HOLD,
    KILL_IMPORT_ENV,
    PROBES,
    STICK_IMPORT_ENV,
    block,
    end_early,
    fork_and_exit,
    hand_the_socket_on_and_exit,
    own_pid,
    preview_unreadable,
    request_unreadable,
    send_unreadable_frame,
    socket_in_children,
    wait_slowly,
)

from fxtr.core.entity_data import EntityID, FxtrDataValue, StorableFxtrDataValue
from fxtr.entity_defns.array import Array
from fxtr.experiment.registry import FunctionRegistry
from fxtr.experiment.steps import PreviewSource
from fxtr.runner.session import AttemptError, AttemptID, StepAssignment
from fxtr.runner.worker_pool import frames
from fxtr.runner.worker_pool import pool as pool_module
from fxtr.runner.worker_pool.pool import WorkerPool
from fxtr.runner.worker_pool.process import Watchdog

pytestmark = pytest.mark.anyio

REGISTRY = FunctionRegistry(PROBES)


class Session:
    """A step run session that records its outcome: ``result``, or ``error``."""

    def __init__(self, probe: Any, attempt: str = "a") -> None:
        self.run_id = AttemptID(attempt)
        self.assignment = StepAssignment(
            attempt_id=self.run_id, step_name=probe.name, cache_key=attempt, inputs=frozendict()
        )
        self.result: Array[Any] | None = None
        self.error: AttemptError | None = None
        self.logged = anyio.Event()
        self.previews: list[PreviewSource] = []

    @property
    def ended(self) -> bool:
        return self.result is not None or self.error is not None

    def value(self) -> Any:
        assert self.result is not None, self.error
        return self.result.item()

    def log_message(self, message: str) -> None:
        self.logged.set()

    def preview_step(self, value: PreviewSource) -> None:
        self.previews.append(value)

    def is_known(self, entity_id: EntityID) -> bool:
        return False

    async def store_raw_data(self, data: StorableFxtrDataValue) -> EntityID:
        raise NotImplementedError

    async def load_raw_data(self, entity_id: EntityID) -> FxtrDataValue:
        raise NotImplementedError

    async def complete_step(self, result: Array[Any]) -> None:
        if not self.ended:
            self.result = result

    async def fail(self, error: AttemptError) -> None:
        if not self.ended:
            self.error = error

    async def abandon(self, reason: str) -> None:
        raise NotImplementedError


async def run(pool: WorkerPool, session: Session) -> None:
    """Execute one session with the pool's executor."""
    await pool.executor()(session)  # pyright: ignore[reportArgumentType]


async def run_all(pool: WorkerPool, *sessions: Session) -> None:
    """Execute the sessions at once, and return when the pool's executor has ended them all."""
    async with anyio.create_task_group() as tg:
        for session in sessions:
            tg.start_soon(run, pool, session)


# ---- a worker that does not start ----


async def test_a_worker_killed_while_it_starts_fails_the_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(KILL_IMPORT_ENV, "1")
    sessions = [Session(own_pid, str(i)) for i in range(4)]
    async with WorkerPool(2, REGISTRY) as pool:
        with anyio.fail_after(20):
            await run_all(pool, *sessions)
    for session in sessions:
        assert session.error is not None
        assert session.error.type_name.endswith("WorkerSetupError")
        assert "killed by SIGKILL" in session.error.message


async def test_a_worker_whose_import_never_ends_does_not_hold_back_the_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(STICK_IMPORT_ENV, str(tmp_path / "first"))
    monkeypatch.setattr(pool_module, "START_SPREAD", 0.5)
    monkeypatch.setattr(pool_module, "SHUTDOWN_TIMEOUT", 0.5)
    sessions = [Session(own_pid, str(i)) for i in range(4)]
    async with WorkerPool(2, REGISTRY) as pool:
        with anyio.fail_after(20):
            await run_all(pool, *sessions)
    # The worker that started ran every step.
    assert len({session.value() for session in sessions}) == 1


async def test_a_worker_process_that_cannot_start_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pool_module.sys, "executable", "/nonexistent/python")
    session = Session(own_pid)
    async with WorkerPool(1, REGISTRY) as pool:
        with anyio.fail_after(20):
            await run_all(pool, session)
    assert session.error is not None and session.error.type_name.endswith("WorkerSetupError")
    assert "could not be started" in session.error.message
    assert "import" not in session.error.message.splitlines()[0]


# ---- a worker that dies while something else holds its socket ----


@pytest.mark.parametrize("probe", [fork_and_exit, hand_the_socket_on_and_exit])
async def test_a_worker_that_dies_is_noticed_while_its_child_lives(probe: Any) -> None:
    session = Session(probe)
    started = time.monotonic()
    async with WorkerPool(1, REGISTRY) as pool:
        with anyio.fail_after(HOLD - 2):
            await run_all(pool, session)
    assert session.error is not None and session.error.type_name.endswith("WorkerExitedError")
    assert "exit status 3" in session.error.message
    assert time.monotonic() - started < HOLD / 2


async def test_the_children_of_a_worker_do_not_get_its_socket() -> None:
    session = Session(socket_in_children)
    async with WorkerPool(1, REGISTRY) as pool:
        await run_all(pool, session)
    assert session.value() == 0


# ---- a frame that the host cannot read ----


async def test_a_preview_that_the_host_cannot_read_is_dropped() -> None:
    bad = Session(preview_unreadable, "bad")
    others = [Session(wait_slowly, str(i)) for i in range(3)]
    async with WorkerPool(1, REGISTRY) as pool:
        await run_all(pool, bad, *others)
    # The step that published the preview completes, and so do the other steps of its worker.
    assert bad.previews == [] and bad.value() == others[0].value()
    assert all(other.error is None for other in others)


async def test_a_request_that_the_host_cannot_read_fails_its_step_alone() -> None:
    bad = Session(request_unreadable, "bad")
    others = [Session(wait_slowly, str(i)) for i in range(3)]
    async with WorkerPool(1, REGISTRY) as pool:
        await run_all(pool, bad, *others)
    assert bad.error is not None and "only the process that made this value" in bad.error.message
    assert all(other.error is None and other.value() for other in others)


async def test_a_frame_that_the_host_cannot_read_stops_the_worker_and_says_why() -> None:
    session = Session(send_unreadable_frame)
    async with WorkerPool(1, REGISTRY) as pool:
        with anyio.fail_after(20):
            await run_all(pool, session)
    assert session.error is not None and session.error.type_name.endswith("WorkerExitedError")
    assert "the host could not handle a frame from it" in session.error.message
    assert "only the process that made this value" in session.error.message


def test_a_class_of_the_workers_main_file_is_the_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    # A worker runs the host's ``__main__`` file as ``__mp_main__``, and pickles its classes so.
    Progress = type("Progress", (), {"__module__": "__mp_main__"})
    worker_main = types.ModuleType("__mp_main__")
    monkeypatch.setattr(worker_main, "Progress", Progress, raising=False)
    monkeypatch.setitem(sys.modules, "__mp_main__", worker_main)
    packed = frames.pack(Progress())
    # The host has the class in ``__main__``, and no module ``__mp_main__``.
    monkeypatch.delitem(sys.modules, "__mp_main__")
    monkeypatch.setattr(sys.modules["__main__"], "Progress", Progress, raising=False)
    with pytest.raises(ModuleNotFoundError):
        pickle.loads(packed)
    assert type(frames.unpack(packed)) is Progress


LAUNCHER = """
    import dataclasses
    import json
    import sys

    import anyio

    from fxtr.entity_defns.dataclass_entity import DataclassEntity
    from fxtr.experiment.registry import FunctionRegistry
    from fxtr.experiment.steps import StepContext, step
    from fxtr.runner.worker_pool.pool import WorkerPool
    from test_runner_worker_pool_failures import Session, run_all


    @dataclasses.dataclass(frozen=True, kw_only=True)
    class Progress(DataclassEntity, fxtr_type="test.fxtr.worker_pool.progress"):
        done: int


    @step(name="test.fxtr.worker_pool.launcher_step", inputs={}, output=int)
    async def launcher_step(context: StepContext) -> int:
        context.preview(Progress(done=1))
        await anyio.sleep(0.5)
        return 7


    async def main() -> None:
        session = Session(launcher_step)
        async with WorkerPool(1, FunctionRegistry([launcher_step])) as pool:
            await run_all(pool, session)
        previews = [isinstance(preview, Progress) for preview in session.previews]
        print(json.dumps({"value": session.value(), "previews": previews}))


    if __name__ == "__main__":
        anyio.run(main)
"""
"""A launcher script: its step, and the class of the step's preview, are in ``__main__``."""


def test_a_step_of_the_launcher_script_publishes_a_preview_of_its_class(tmp_path: Path) -> None:
    script = tmp_path / "launcher.py"
    script.write_text(textwrap.dedent(LAUNCHER))
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    done = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, env=env, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"value": 7, "previews": [True]}


# ---- a step with no outcome ----


class _SaveFails(Session):
    """A session whose ``complete_step`` waits for ``release`` and then raises."""

    def __init__(self, probe: Any) -> None:
        super().__init__(probe)
        self.saving = anyio.Event()
        self.release = anyio.Event()

    async def complete_step(self, result: Array[Any]) -> None:
        self.saving.set()
        await self.release.wait()
        raise OSError("the database went away")


async def test_a_result_that_is_not_saved_after_the_worker_died_fails_the_step() -> None:
    session = _SaveFails(own_pid)
    async with WorkerPool(1, REGISTRY) as pool:
        with anyio.fail_after(20):
            async with anyio.create_task_group() as tg:
                tg.start_soon(run, pool, session)
                await session.saving.wait()
                (worker,) = pool._workers  # pyright: ignore[reportPrivateUsage]
                worker.process.kill()
                while not worker.exited:
                    await anyio.sleep(0.01)
                await anyio.sleep(0.1)
                session.release.set()
    assert session.error is not None and "the database went away" in session.error.message


async def test_a_worker_that_ends_a_step_with_no_outcome_fails_the_step() -> None:
    session = Session(end_early)
    async with WorkerPool(1, REGISTRY) as pool:
        with anyio.fail_after(20):
            await run_all(pool, session)
    assert session.error is not None and "neither a result nor an error" in session.error.message


# ---- a worker that does not answer ----


async def test_a_worker_that_has_not_stopped_a_cancelled_step_gets_no_new_steps() -> None:
    blocked = Session(block, "blocked")
    later = [Session(own_pid, str(i)) for i in range(4)]
    async with WorkerPool(2, REGISTRY) as pool:
        async with anyio.create_task_group() as tg:
            tg.start_soon(run, pool, blocked)
            await blocked.logged.wait()
            await anyio.sleep(0.5)  # the step is now in its call
            tg.cancel_scope.cancel()
        # The worker that ran the cancelled step is still in the step's call.
        started = time.monotonic()
        await run_all(pool, *later)
        assert time.monotonic() - started < BLOCK / 2
    assert len({session.value() for session in later}) == 1


# ---- the worker's watchdog ----


def test_the_watchdog_warns_when_the_loop_stands_still(caplog: pytest.LogCaptureFixture) -> None:
    exits: list[int] = []
    watchdog = Watchdog(1, blocked_warning=10.0, getppid=lambda: 1, exit=exits.append)
    warnings = lambda: [r for r in caplog.records if "does not await" in r.getMessage()]  # noqa: E731
    with caplog.at_level(logging.WARNING):
        watchdog.check(500.0)  # it does not watch the loop yet
        watchdog.last_beat = 100.0
        watchdog.check(109.0)
        assert warnings() == []
        watchdog.check(110.0)
        assert len(warnings()) == 1 and "for 10 s" in warnings()[0].getMessage()
        # The next warning comes when the time has doubled.
        watchdog.check(119.0)
        assert len(warnings()) == 1
        watchdog.check(120.0)
        assert len(warnings()) == 2
        # The loop ran again: the next stand still is a new one.
        watchdog.last_beat = 121.0
        watchdog.check(122.0)
        watchdog.check(131.0)
        assert len(warnings()) == 3
    assert exits == []


async def test_the_watchdog_names_the_call_that_the_loop_is_in(
    caplog: pytest.LogCaptureFixture,
) -> None:
    watchdog = Watchdog(os.getppid(), blocked_warning=0.2, interval=0.05)
    done = threading.Event()

    def look() -> None:
        while not done.wait(0.05):
            watchdog.check(time.monotonic())

    thread = threading.Thread(target=look)
    thread.start()
    try:
        with caplog.at_level(logging.WARNING):
            async with anyio.create_task_group() as tg:
                tg.start_soon(watchdog.beat)
                await anyio.sleep(0.1)
                time.sleep(0.6)  # the call that does not await
                watchdog.stop()
    finally:
        done.set()
        thread.join()
    (first, *_) = [r.getMessage() for r in caplog.records if "does not await" in r.getMessage()]
    assert "time.sleep(0.6)  # the call that does not await" in first


def test_the_watchdog_ends_a_worker_whose_host_is_gone() -> None:
    exits: list[int] = []
    watchdog = Watchdog(41, exit_after=10.0, getppid=lambda: 1, exit=exits.append)
    watchdog.check(100.0)
    watchdog.check(109.0)  # the worker still has time to exit by itself
    assert exits == []
    watchdog.check(110.0)
    assert exits == [1]


HOST = """
    import socket
    import subprocess
    import sys
    import time

    from fxtr.runner.worker_pool import frames

    parent, child = socket.socketpair()
    run = "import sys; from fxtr.runner.worker_pool.process import main;"
    run += " main(sys.argv, host_gone_timeout=0.5)"
    worker = subprocess.Popen(
        [sys.executable, "-c", run, str(child.fileno())], pass_fds=[child.fileno()]
    )
    setup = frames.Setup(sys_path=tuple(sys.path), modules=("worker_pool_steps",), main_path=None)
    parent.sendall(frames.encode(setup))
    print(worker.pid, flush=True)
    time.sleep(60)
"""
"""A host that starts one worker, has it import ``worker_pool_steps``, and says its process id."""


def test_a_worker_in_a_call_ends_when_its_host_is_killed(tmp_path: Path) -> None:
    # The worker's import never returns (``STICK_IMPORT_ENV`` names a file that exists), so the
    # worker is in a call that does not await, and cannot read the end of its socket.
    stuck = tmp_path / "exists"
    stuck.touch()
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path), STICK_IMPORT_ENV: str(stuck)}
    host = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(HOST)], stdout=subprocess.PIPE, text=True, env=env
    )
    try:
        assert host.stdout is not None
        worker = int(host.stdout.readline())
        time.sleep(1.0)  # the worker starts, and is in its import
        os.kill(worker, 0)  # it runs
        host.kill()
        host.wait()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                os.kill(worker, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        os.kill(worker, signal.SIGKILL)
        pytest.fail("the worker outlived its host")
    finally:
        host.kill()
