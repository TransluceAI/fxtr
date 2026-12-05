"""The driver watch: the host's loop run for real under `sh` (with its sleeps shortened), and the
driver's heartbeats beside a block."""

import subprocess
import time
from pathlib import Path

import anyio
import pytest

from behaviors.rollouts.agents import driver_watch
from behaviors.rollouts.agents.driver_watch import (
    HEARTBEAT_FILE,
    check_timeout,
    kept_alive,
    watch_script,
)

pytestmark = pytest.mark.anyio

_TICK_S = 0.1


def _watch(
    tmp_path: Path, *, timeout_s: float, first_s: float
) -> tuple[subprocess.Popen[bytes], Path, Path]:
    """The loop as a process, with `tmp_path` files for its heartbeat and for what `end` leaves,
    and every sleep cut to `_TICK_S` (the loop counts sleeps, not seconds)."""
    heartbeat, ended = tmp_path / "heartbeat", tmp_path / "ended"
    script = watch_script(timeout_s=timeout_s, first_s=first_s, end=f"touch {ended}; exit 0")
    assert script.count(HEARTBEAT_FILE) == 3
    step = int(script.split("sleep ")[1].split(";")[0])
    script = script.replace(HEARTBEAT_FILE, str(heartbeat)).replace(
        f"sleep {step}", f"sleep {_TICK_S}"
    )
    return subprocess.Popen(["sh", "-c", script]), heartbeat, ended


def _ticks(timeout_s: float) -> float:
    """How long the shortened loop takes to count `timeout_s`."""
    return timeout_s / max(1, min(5, int(timeout_s // 6))) * _TICK_S


def test_a_host_that_never_hears_from_its_driver_ends_after_the_first_wait(tmp_path: Path) -> None:
    process, _, ended = _watch(tmp_path, timeout_s=30.0, first_s=60.0)
    try:
        time.sleep(_ticks(30.0) * 1.3)
        assert not ended.exists(), "the first heartbeat gets the longer wait"
        process.wait(timeout=_ticks(60.0) * 3)
        assert ended.exists()
    finally:
        process.kill()


def test_a_host_runs_while_heartbeats_come_and_ends_once_they_stop(tmp_path: Path) -> None:
    process, heartbeat, ended = _watch(tmp_path, timeout_s=60.0, first_s=60.0)
    try:
        deadline = time.monotonic() + _ticks(60.0) * 2.5
        while time.monotonic() < deadline:
            heartbeat.touch()
            time.sleep(_TICK_S / 2)
        assert process.poll() is None and not ended.exists(), "several timeouts later, still up"
        process.wait(timeout=_ticks(60.0) * 3)
        assert ended.exists()
    finally:
        process.kill()


def test_a_heartbeat_left_on_the_disk_counts_for_nothing(tmp_path: Path) -> None:
    (tmp_path / "heartbeat").touch()  # as a snapshot of another host would carry
    process, heartbeat, ended = _watch(tmp_path, timeout_s=30.0, first_s=30.0)
    try:
        process.wait(timeout=_ticks(30.0) * 3)
        assert ended.exists() and not heartbeat.exists()
    finally:
        process.kill()


def test_a_timeout_too_short_to_tell_a_slow_beat_from_a_lost_driver_is_refused() -> None:
    check_timeout(None)
    check_timeout(15.0)
    for call in (
        lambda: check_timeout(5.0),
        lambda: watch_script(timeout_s=5.0, first_s=9, end=":"),
    ):
        with pytest.raises(ValueError, match="at least 15s"):
            call()


@pytest.fixture
def fast_beats(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(driver_watch, "beat_interval_s", lambda timeout_s: 0.01)


async def test_the_driver_beats_for_the_duration_of_the_block(fast_beats: None) -> None:
    beats: list[float] = []

    async def touch() -> None:
        beats.append(anyio.current_time())

    async with kept_alive(touch, timeout_s=30.0):
        await anyio.sleep(0.1)
    during = len(beats)
    assert during >= 3
    await anyio.sleep(0.05)
    assert len(beats) == during, "none after the block"

    async with kept_alive(touch, timeout_s=None):
        await anyio.sleep(0.05)
    assert len(beats) == during, "no watch, no beats"


async def test_a_failed_or_hung_beat_disturbs_nothing(fast_beats: None) -> None:
    calls: list[int] = []

    async def touch() -> None:
        calls.append(len(calls))
        if len(calls) == 1:
            raise OSError("the host can't be reached")
        if len(calls) == 2:
            await anyio.sleep_forever()

    async with kept_alive(touch, timeout_s=30.0):
        await anyio.sleep(0.2)
    assert len(calls) >= 4, "the beats went on after one failed and one hung"


async def test_a_slow_beat_has_the_whole_timeout_and_holds_up_no_other(fast_beats: None) -> None:
    landed: list[int] = []
    started: list[int] = []

    async def touch() -> None:
        index = len(started)
        started.append(index)
        await anyio.sleep(0.1)  # ten intervals
        landed.append(index)

    async with kept_alive(touch, timeout_s=30.0):
        await anyio.sleep(0.25)
    assert len(started) >= 10, "a beat every interval, whatever the earlier ones are doing"
    assert landed[:3] == [0, 1, 2], "and each one lands"


async def test_beats_that_stop_landing_are_warned_about_once(
    fast_beats: None, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed exit is a missed beat: the provider's `touch` raises for it."""
    failing = True

    async def touch() -> None:
        if failing:
            raise OSError("exit 255")

    beats = driver_watch._Beats(touch, timeout_s=0.2)  # pyright: ignore[reportPrivateUsage]
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(beats.run)
        await anyio.sleep(0.3)
        warnings = [r for r in caplog.records if "no heartbeat has reached the host" in r.message]
        assert len(warnings) == 1, "once, not at every beat"
        failing = False
        await anyio.sleep(0.05)
        assert not beats.warned, "a beat that lands clears it"
        tasks.cancel_scope.cancel()


async def test_what_the_block_raises_comes_out_as_itself(fast_beats: None) -> None:
    async def touch() -> None:
        return None

    with pytest.raises(KeyError, match="mine"):
        async with kept_alive(touch, timeout_s=30.0):
            await anyio.sleep(0.02)
            raise KeyError("mine")
    with anyio.move_on_after(0.05) as scope:
        async with kept_alive(touch, timeout_s=30.0):
            await anyio.sleep_forever()
    assert scope.cancelled_caught, "a cancelled block is cancelled, not an error"
