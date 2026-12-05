"""Tests for the driver: the primary run, then a verification run if verification held the return,
over a fake attempt. The executor is a recording stand-in, or the in-process executor with a real
workflow body. Cancelling the scope around the driver stops the body."""

from __future__ import annotations

from collections.abc import Collection
from typing import Literal

import anyio
import pytest
from frozendict import frozendict
from runs_testing import FakeAttempt, identity

from fxtr.entity_defns.array import ArrayType
from fxtr.experiment.handles import ArrayHandle
from fxtr.experiment.registry import FunctionRegistry
from fxtr.experiment.workflows import WorkflowContext, workflow
from fxtr.runner.assembly import WorkflowRun
from fxtr.runner.driver import drive_workflow_attempt, in_process_executor, verification_run_id
from fxtr.runner.session import AttemptError, AttemptID, NodeToken, RunSession

pytestmark = pytest.mark.anyio

RUN = AttemptID("attempt-1")
INPUTS = frozendict({"x": (identity(0), ArrayType.of(("[k: int]", int)))})


class Body:
    """An executor standing in for a worker: runs a scripted body on each run it is handed and
    records the runs' ids and modes."""

    def __init__(self, *, raise_on: Collection[str] = ()) -> None:
        self.runs: list[tuple[AttemptID, str]] = []
        self.raise_on = raise_on

    async def __call__(self, session: RunSession) -> None:
        assert isinstance(session, WorkflowRun)
        self.runs.append((session.run_id, session.mode))
        if session.mode in self.raise_on:
            await session.fail(AttemptError("ValueError", "boom", ""))
            return
        session.emit_combine(NodeToken(1), {"a": NodeToken(0)}, "exact")
        await session.complete_workflow(NodeToken(1))


async def test_without_verification_the_body_runs_once() -> None:
    attempt, body = FakeAttempt(inputs=INPUTS), Body()
    await drive_workflow_attempt(attempt, body, run_id=RUN, verify_determinism=False)
    assert body.runs == [(RUN, "primary")]
    assert attempt.calls[-1][0] == "record_return"


async def test_verification_runs_the_body_again_and_records_once() -> None:
    attempt, body = FakeAttempt(inputs=INPUTS), Body()
    await drive_workflow_attempt(attempt, body, run_id=RUN, verify_determinism=True)
    assert body.runs == [(RUN, "primary"), (verification_run_id(RUN), "verification")]
    assert [c[0] for c in attempt.calls] == ["emit", "hold_return", "record_return"]
    assert attempt.verification_phase == "agreed"


async def test_a_failed_primary_run_gets_no_verification() -> None:
    attempt, body = FakeAttempt(inputs=INPUTS), Body(raise_on={"primary"})
    await drive_workflow_attempt(attempt, body, run_id=RUN, verify_determinism=True)
    assert body.runs == [(RUN, "primary")]
    assert attempt.ended and attempt.calls[-1] == ("fail", "ValueError", False)


async def test_a_verification_run_that_raises_fails_the_attempt() -> None:
    attempt, body = FakeAttempt(inputs=INPUTS), Body(raise_on={"verification"})
    await drive_workflow_attempt(attempt, body, run_id=RUN, verify_determinism=True)
    assert len(body.runs) == 2
    assert attempt.ended and attempt.calls[-1] == ("fail", "DeterminismError", False)


@workflow(
    inputs={"x": ("[k: int]", int)}, output=("[copy: str, k: int]", int), name="test.driver.wf"
)
async def wf(context: WorkflowContext, x: ArrayHandle[int]) -> ArrayHandle[int]:
    context.log("hi")
    return context.stack({"a": x}, dim="copy")


async def test_the_in_process_executor_runs_a_real_body_and_its_verification() -> None:
    attempt = FakeAttempt(inputs=INPUTS, workflow_name=wf.name)
    execute = in_process_executor(FunctionRegistry([wf]))
    await drive_workflow_attempt(attempt, execute, run_id=RUN, verify_determinism=True)
    # The verification run's log line is dropped, and its emit is checked, not recorded.
    assert [c[0] for c in attempt.calls] == ["log", "emit", "hold_return", "record_return"]
    assert attempt.verification_phase == "agreed"


@pytest.mark.parametrize(
    ("stopped_in", "phase"), [("primary", "recording"), ("verification", "verifying")]
)
async def test_cancelling_the_driver_stops_the_body_and_starts_no_further_run(
    stopped_in: Literal["primary", "verification"], phase: str
) -> None:
    """How a backend stops a body: it cancels the scope the driver runs in. The cancellation
    leaves the driver, nothing records the return, and the run reports nothing."""
    entered: list[int] = []
    stop_on = 1 if stopped_in == "primary" else 2

    @workflow(
        inputs={"x": ("[k: int]", int)},
        output=("[copy: str, k: int]", int),
        name=f"test.driver.blocking.{stopped_in}",
    )
    async def blocking(context: WorkflowContext, x: ArrayHandle[int]) -> ArrayHandle[int]:
        entered.append(1)
        handle = context.stack({"a": x}, dim="copy")
        if len(entered) == stop_on:
            await anyio.sleep_forever()
        return handle

    attempt = FakeAttempt(inputs=INPUTS, workflow_name=blocking.name)
    execute = in_process_executor(FunctionRegistry([blocking]))
    driver_returned = False
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                nonlocal driver_returned
                await drive_workflow_attempt(attempt, execute, run_id=RUN, verify_determinism=True)
                driver_returned = True

            tg.start_soon(drive)
            await anyio.wait_all_tasks_blocked()
            assert len(entered) == stop_on
            tg.cancel_scope.cancel()
    assert not driver_returned
    assert len(entered) == stop_on
    assert attempt.verification_phase == phase
    assert not attempt.ended
    assert [c[0] for c in attempt.calls] == (
        ["emit"] if stopped_in == "primary" else ["emit", "hold_return"]
    )
