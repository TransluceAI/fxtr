"""A host ends itself when it stops hearing from its driver.

A host (a VM obtained for one environment or one build) is terminated by its driver on the way
out of the block that obtained it. A driver that ends without unwinding (killed, out of memory,
its machine lost or asleep) never gets there, and the host would run on to its lifetime, hours
later. So a host watches for its driver, with two halves that share only a file's path:

* `watch_script` is a shell loop the host runs as root from boot, before anything untrusted
  runs on it. The driver's heartbeat creates `HEARTBEAT_FILE`; the loop removes the file each
  time it sees it. When no heartbeat has come for `timeout_s`, it runs `end`, the provider's
  own command for ending the machine. It counts its own sleeps instead of reading a clock, so a
  clock set at boot can't end a host, and it starts by removing the file, so a heartbeat left in
  a disk image (a snapshot of another host) counts for nothing.
* `kept_alive` is the driver's side: for the duration of a block it creates the file on the
  host every few seconds, through whatever `touch` the provider has (an exec, an SSH command).
  Each beat is a task of its own, so a slow one doesn't hold up the next, and has the whole
  timeout to land. A beat that fails is skipped; the block is not disturbed, and a warning is
  logged once the host has gone half its timeout without one.

The first heartbeat can only come once the host can be reached, so the loop waits `first_s` for
it, however long a boot may take, and `timeout_s` after that.

This bounds what a lost driver costs to `timeout_s`. It also ends a host whose driver is alive
and can't reach it for that long (a driver whose event loop is blocked, or whose machine
sleeps), which is the same thing seen from the host. The watch is a courtesy of the guest: root
on the host can stop it, so the host's lifetime, enforced outside the guest, stays the bound
that holds whatever runs there.
"""

import contextlib
import logging
import shlex
from collections.abc import AsyncIterator, Awaitable, Callable

import anyio

logger = logging.getLogger(__name__)

# How long a host outlives a driver it has stopped hearing from, unless a caller says otherwise.
DEFAULT_DRIVER_TIMEOUT_S = 300.0
# Where the driver's heartbeat lands on the host.
HEARTBEAT_FILE = "/run/behaviors-driver-heartbeat"
# A timeout is at least this long: the loop's sleeps and a beat's round trip need room.
MIN_TIMEOUT_S = 15.0


def check_timeout(timeout_s: float | None) -> None:
    """Raise `ValueError` for a timeout too short to tell a slow beat from a lost driver."""
    if timeout_s is not None and timeout_s < MIN_TIMEOUT_S:
        raise ValueError(
            f"a driver timeout must be at least {MIN_TIMEOUT_S:g}s (or None for no watch), "
            f"not {timeout_s:g}s"
        )


def beat_interval_s(timeout_s: float) -> float:
    """How often the driver beats: several beats fit in a timeout, so losing a few ends nothing."""
    return max(2.0, min(30.0, timeout_s / 6))


def watch_script(*, timeout_s: float, first_s: float, end: str) -> str:
    """The host's loop, as a POSIX shell script: run `end` (a shell command) once no heartbeat
    has come for `timeout_s`, or for `first_s` when none has come yet. It keeps running `end`
    every few seconds after that, in case one attempt didn't end the machine."""
    check_timeout(timeout_s)
    step = max(1, min(5, int(timeout_s // 6)))
    file = shlex.quote(HEARTBEAT_FILE)
    return (
        f"rm -f {file}; idle=0; limit={int(max(first_s, timeout_s))}; "
        f"while :; do sleep {step}; "
        f"if [ -e {file} ]; then rm -f {file}; idle=0; limit={int(timeout_s)}; "
        f"else idle=$((idle+{step})); fi; "
        f'if [ "$idle" -ge "$limit" ]; then {end}; fi; '
        "done"
    )


class _Beats:
    """The driver's beats to one host: one started every `interval_s`, each with `timeout_s` to
    land (a later one is no use to the host), none waiting for another."""

    def __init__(self, touch: Callable[[], Awaitable[object]], timeout_s: float) -> None:
        self.touch = touch
        self.timeout_s = timeout_s
        self.last_landed = anyio.current_time()
        self.warned = False

    async def run(self) -> None:
        interval_s = beat_interval_s(self.timeout_s)
        async with anyio.create_task_group() as beats:
            while True:
                beats.start_soon(self._one)
                await anyio.sleep(interval_s)
                silent_s = anyio.current_time() - self.last_landed
                if silent_s > self.timeout_s / 2 and not self.warned:
                    self.warned = True
                    logger.warning(
                        "no heartbeat has reached the host for %.0fs; it ends itself after %.0fs "
                        "without one",
                        silent_s,
                        self.timeout_s,
                    )

    async def _one(self) -> None:
        try:
            with anyio.fail_after(self.timeout_s):
                await self.touch()
        except Exception as exc:  # the host may be gone, which its own caller will find out
            logger.debug("a heartbeat to the host failed: %s: %s", type(exc).__name__, exc)
            return
        self.last_landed = anyio.current_time()
        self.warned = False


@contextlib.asynccontextmanager
async def kept_alive(
    touch: Callable[[], Awaitable[object]], *, timeout_s: float | None
) -> AsyncIterator[None]:
    """Run the block with heartbeats to a host beside it. `touch` creates `HEARTBEAT_FILE` on
    the host, and raises if it couldn't; `timeout_s` is the host's (`watch_script`'s), and None
    runs the block alone.

    The beats run in a task group around the block, which would deliver anything the block
    raises inside an exception group; a group holding one exception is unwrapped, so the block's
    own error comes out as itself."""
    if timeout_s is None:
        yield
        return
    only: BaseException | None = None
    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(_Beats(touch, timeout_s).run)
            try:
                yield
            finally:
                tasks.cancel_scope.cancel()
    except BaseExceptionGroup as group:
        only = _only_exception(group)
        if only is None:
            raise
    if only is not None:  # raised outside the handler, so the group doesn't become its context
        raise only


def _only_exception(group: BaseExceptionGroup[BaseException]) -> BaseException | None:
    """The one exception `group` holds, through nested groups of one, or None if it holds more."""
    while len(group.exceptions) == 1:
        inner = group.exceptions[0]
        if not isinstance(inner, BaseExceptionGroup):
            return inner
        group = inner
    return None
