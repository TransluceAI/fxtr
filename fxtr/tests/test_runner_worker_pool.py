"""The worker pool: jobs whose steps run in worker processes, through the local client.

The steps and workflows are in ``worker_pool_steps.py``, a module that the workers import. Each
test enters a client with two workers and runs a job against a fresh Postgres schema.
"""

from __future__ import annotations

import os
import sys

import anyio
import pytest
from postgres_testing import a_client
from worker_pool_steps import (
    BLOB_COUNT,
    FAIL_IMPORT_ENV,
    STEPS,
    Note,
    crash_one,
    double_each_slowly,
    double_slowly,
    ids,
    log_preview_and_fail_once,
    make_one_note,
    process_ids,
    store_and_load_each,
    store_blobs_once,
    wait_long_each,
)

from fxtr.entity_defns.array import Array
from fxtr.runner.session import AttemptID
from fxtr.runner.worker_pool import frames
from fxtr.runner.worker_pool.pool import setup_for

pytest.importorskip("sqlalchemy")

from sqlalchemy import select  # noqa: E402

from fxtr.runner.postgres import schema  # noqa: E402
from fxtr.runner.postgres.client import LocalProjectClient  # noqa: E402
from fxtr.runner.postgres.database import Database  # noqa: E402
from fxtr.runner.postgres.runner import RunLimits  # noqa: E402

pytestmark = pytest.mark.anyio

TWO_WORKERS = RunLimits(steps=16, workers=2)


def pooled(database: Database) -> LocalProjectClient:
    return a_client(database, *STEPS, limits=TWO_WORKERS)


async def test_steps_run_in_the_workers_and_workflows_here(database: Database) -> None:
    async with pooled(database) as client:
        status = await client.run(process_ids, {"ids": ids(16)})
        assert status.state == "succeeded", status.errors
        result = await (await client.job(status.job_id)).result()
    pids = set(result.raw_values())
    # Two workers ran the steps; neither is this process, which ran the workflow.
    assert len(pids) == 2 and os.getpid() not in pids


async def test_a_step_stores_loads_and_returns_entities(database: Database) -> None:
    async with pooled(database) as client:
        status = await client.run(store_and_load_each, {"ids": ids(4)})
        assert status.state == "succeeded", status.errors
        result = await (await client.job(status.job_id)).result()
        assert dict(result.raw_items()) == {(i,): f"note {i}" for i in range(4)}

        status = await client.run(make_one_note, {"x": Array.scalar(5, int)})
        assert status.state == "succeeded", status.errors
        note_id = (await (await client.job(status.job_id)).result()).item()
        assert await client.load(note_id, as_type=Note) == Note(text="made 5")


async def test_a_step_that_stores_more_than_the_high_water_mark_succeeds(
    database: Database,
) -> None:
    # The step waits for room after each store over the mark, and the host keeps writing.
    assert BLOB_COUNT << 20 > frames.HIGH_WATER
    async with pooled(database) as client:
        status = await client.run(store_blobs_once, {"x": Array.scalar(1, int)})
        assert status.state == "succeeded", status.errors
        assert (await (await client.job(status.job_id)).result()).item() == BLOB_COUNT


async def test_logs_previews_and_errors_reach_the_host(database: Database) -> None:
    async with pooled(database) as client:
        status = await client.run(log_preview_and_fail_once, {"x": Array.scalar(3, int)})
    assert status.state == "stopped" and status.failed
    (error,) = status.step_errors.values()
    assert error.type_name.endswith("ValueError") and error.message == "step 3 gave up"
    async with database.transaction() as tx:
        lines = (
            await tx.execute(
                select(schema.attempt_logs.c.message).order_by(schema.attempt_logs.c.seq)
            )
        ).scalars()
        assert list(lines) == ["first line of 3", "second line of 3"]
        # A failed step keeps its last preview, which the worker built from the step's function.
        (seq,) = (await tx.execute(select(schema.attempt_previews.c.seq))).scalars()
        assert seq == 1


async def test_a_worker_that_exits_fails_its_steps_and_is_replaced(database: Database) -> None:
    async with pooled(database) as client:
        status = await client.run(crash_one, {"ids": ids(16)})
        assert status.state == "stopped" and status.failed
        errors = status.step_errors
        failed = [e for e in errors.values() if e.type_name.endswith("WorkerExitedError")]
        assert failed and len(failed) == len(errors), errors
        assert "exit status 3" in failed[0].message
        # The steps on the other worker completed; the job fails on the crashed worker's alone.
        assert len(failed) < 16
        # A replacement worker runs the next job, where nothing crashes.
        status = await client.run(process_ids, {"ids": ids(8)})
        assert status.state == "succeeded", status.errors


async def test_a_worker_that_cannot_import_the_steps_fails_every_step(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(FAIL_IMPORT_ENV, "1")
    async with pooled(database) as client:
        status = await client.run(process_ids, {"ids": ids(2)})
    assert status.state == "stopped" and status.failed
    messages = [e.message for e in status.step_errors.values()]
    assert messages and all("refuses to import" in m for m in messages)


async def test_a_hard_cancel_stops_the_steps_in_the_workers(database: Database) -> None:
    async with pooled(database) as client:
        handle = await client.submit(wait_long_each, {"ids": ids(4)})
        running = (
            select(schema.attempts.c.id)
            .where(schema.attempts.c.kind == "step")
            .where(schema.attempts.c.state == "running")
        )
        with anyio.fail_after(30):
            while True:
                async with database.transaction() as tx:
                    if len((await tx.execute(running)).all()) == 4:
                        break
                await anyio.sleep(0.05)
            await handle.cancel(hard=True)
            status = await handle.wait()
        assert status.state == "stopped" and status.reason == "cancelled"
        async with database.transaction() as tx:
            assert (await tx.execute(running)).all() == []


async def test_a_soft_cancel_lets_the_steps_in_the_workers_finish(database: Database) -> None:
    async with pooled(database) as client:
        handle = await client.submit(double_each_slowly, {"ids": ids(4)})
        with anyio.fail_after(30):
            while not any(e.state == "running" for e in await client.list_cache_entries()):
                await anyio.sleep(0.05)
        await handle.cancel()
        status = await handle.wait()
        assert status.state == "stopped" and status.reason == "cancelled"
        # The steps that were running in the workers finished, and their results are cached.
        entries = await client.list_cache_entries()
        assert entries and {(e.step_name, e.state) for e in entries} == {
            (double_slowly.name, "completed")
        }
        resumed = await client.resume(handle.job_id)
        assert (await resumed.wait()).state == "succeeded"
        assert await resumed.result() == Array.from_items(
            [((i,), 2 * i) for i in range(4)], ids(4).type
        )


def test_the_setup_names_the_modules_of_the_steps() -> None:
    from fxtr.experiment.registry import FunctionRegistry

    setup = setup_for(FunctionRegistry(STEPS))
    assert setup.modules == ("worker_pool_steps",) and setup.main_path is None
    assert setup.sys_path == tuple(sys.path)


def test_frames_round_trip_in_batches() -> None:
    a = AttemptID("a")
    receiver = frames.FrameReceiver(None)  # type: ignore[arg-type]
    data = frames.encode(frames.Log(a, "x")) + frames.encode(frames.Ended(a))
    receiver._buffer += data[:7]
    assert list(receiver._decode()) == []
    receiver._buffer += data[7:]
    assert list(receiver._decode()) == [frames.Log(a, "x"), frames.Ended(a)]


class _HeldStream:
    """A socket whose writes wait until the test lets them through."""

    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.release = anyio.Event()
        self.broken = False

    async def send(self, data: bytes) -> None:
        await self.release.wait()
        if self.broken:
            raise anyio.BrokenResourceError
        self.written.append(data)


async def test_a_sender_over_its_high_water_mark_waits_for_its_writes() -> None:
    stream = _HeldStream()
    sender = frames.FrameSender(stream, high_water=100)  # type: ignore[arg-type]
    a = AttemptID("a")
    async with anyio.create_task_group() as tg:
        tg.start_soon(sender.run)
        sender.send(frames.Log(a, "small"))
        with anyio.fail_after(1):
            await sender.wait_for_room()  # under the mark: no wait
        sender.send(frames.Log(a, "x" * 200))
        sender.send(frames.Log(a, "y" * 200))
        waited = anyio.Event()

        async def wait() -> None:
            await sender.wait_for_room()
            waited.set()

        tg.start_soon(wait)
        await anyio.sleep(0.05)
        assert not waited.is_set()
        stream.release.set()
        with anyio.fail_after(1):
            await waited.wait()
        sender.close()
    assert b"".join(stream.written) == b"".join(
        frames.encode(frames.Log(a, text)) for text in ("small", "x" * 200, "y" * 200)
    )


async def test_a_sender_whose_socket_broke_does_not_wait() -> None:
    stream = _HeldStream()
    sender = frames.FrameSender(stream, high_water=100)  # type: ignore[arg-type]
    async with anyio.create_task_group() as tg:
        tg.start_soon(sender.run)
        sender.send(frames.Log(AttemptID("a"), "x" * 200))
        stream.broken = True
        stream.release.set()
        with anyio.fail_after(1):
            await sender.wait_for_room()
    assert sender.broken


def test_the_limits_refuse_no_workers() -> None:
    with pytest.raises(ValueError, match="workers"):
        RunLimits(workers=0)
