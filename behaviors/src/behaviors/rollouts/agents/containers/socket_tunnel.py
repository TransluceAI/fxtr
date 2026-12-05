"""A local Unix socket forwarded to a remote Docker daemon, re-established when it breaks.

A remote daemon is reached through a local socket served by a forwarder process (see
`remote.py`; Modal's exec forwarder is one). Each forwarder process is one *generation* of the
tunnel, with its own socket path. Everything started through a generation belongs to it: when the
forwarder exits, the generation is lost, and whatever was using it fails with
`DockerConnectionLost`. Nothing started on a lost generation is ever continued on a later one;
resuming work across generations is for the layers above, which open new streams.

A new generation is opened lazily, by the next caller that needs one (`admit`), and only one
attempt runs at a time. It is admitted once its socket answers and, when the tunnel was given an
identity check, once that check confirms the far end is still the expected target. A failed
identity check, a host-key or authentication failure, or an exhausted reconnection budget makes
the loss permanent.
"""

import logging
import shutil
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import anyio
import anyio.abc

from behaviors.rollouts.agents.containers.errors import (
    ContainerError,
    DockerConnectionLost,
    TargetMismatchError,
)

logger = logging.getLogger(__name__)

Probe = Callable[[str], Awaitable[str]]
"""Checks that a `DOCKER_HOST` value answers; returns the daemon's ID. Raises `ContainerError`."""
IdentityCheck = Callable[[str], Awaitable[None]]
"""Raises `TargetMismatchError` when the daemon behind a `DOCKER_HOST` is not the expected one."""
BeforeReconnect = Callable[[], Awaitable[None]]

_POLL_INTERVAL_S = 0.1
_STDERR_TAIL_CHARS = 2000
# A forwarder that fails like this will fail the same way on every attempt.
_PERMANENT_FAILURES = (
    "host key verification failed",
    "remote host identification has changed",
    "permission denied",
)


@dataclass(frozen=True)
class ReconnectPolicy:
    """How hard to try re-establishing a lost tunnel before giving up for good.

    Attributes:
        max_attempts: Attempts per reconnection.
        max_wall_s: Wall time for a whole reconnection: every attempt, hook, identity check and
            pause between attempts.
        initial_backoff_s: Pause after the first failed attempt; doubles up to `max_backoff_s`.
        max_backoff_s: Longest pause between attempts.
        connect_timeout_s: How long a forwarder may take to produce an answering socket.
        attempt_timeout_s: Wall time for one attempt, including the before-reconnect hook and the
            identity check.
    """

    max_attempts: int = 5
    max_wall_s: float = 300.0
    initial_backoff_s: float = 1.0
    max_backoff_s: float = 30.0
    connect_timeout_s: float = 30.0
    attempt_timeout_s: float = 60.0


class TunnelGeneration:
    """One forwarder process and its socket."""

    def __init__(self, number: int, socket_path: Path, pid: int | None = None) -> None:
        self.number = number
        self.socket_path = socket_path
        self.pid = pid
        self.lost: DockerConnectionLost | None = None
        self._lost_event = anyio.Event()
        self._on_lost: dict[int, Callable[[], None]] = {}
        self._next_callback = 0

    @property
    def docker_host(self) -> str:
        return f"unix://{self.socket_path}"

    def on_lost(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Call `callback` when this generation is lost; returns a function that unregisters it."""
        key = self._next_callback
        self._next_callback += 1
        self._on_lost[key] = callback

        def remove() -> None:
            self._on_lost.pop(key, None)

        return remove

    async def wait_lost(self, timeout_s: float) -> bool:
        """Whether this generation is lost, waiting up to `timeout_s` for the loss to be noticed.

        A command that failed because the tunnel died usually finishes a moment before the
        forwarder's exit is observed, so callers give it a short grace period."""
        if self.lost is None:
            with anyio.move_on_after(timeout_s):
                await self._lost_event.wait()
        return self.lost is not None

    def mark_lost(self, error: DockerConnectionLost) -> None:
        if self.lost is not None:
            return
        self.lost = error
        for callback in list(self._on_lost.values()):
            try:
                callback()
            except Exception:  # a failing callback must not stop the others
                logger.exception("on-lost callback failed for generation %d", self.number)
        self._lost_event.set()


@dataclass
class _ReconnectJob:
    """One reconnection: cancellable from the moment it is scheduled, done when its task ends."""

    scope: anyio.CancelScope
    done: anyio.Event


class _AttemptFailed(Exception):
    def __init__(self, reason: str, *, permanent: bool) -> None:
        super().__init__(reason)
        self.permanent = permanent


class SocketTunnel:
    """Generations of a forwarded socket to one remote daemon.

    Args:
        target: Describes the far end, for errors and logs.
        command: The forwarder's argv, given the local socket path it must serve.
        directory: A private (0700) directory for sockets and forwarder stderr; removed on close.
        probe: Checks that a socket answers (see `Probe`).
        task_group: Owns the tasks that watch each forwarder process.
        identity_check: Run on every generation before it is admitted.
        before_reconnect: Run before every reconnection attempt (not before the first
            generation), e.g. to re-point a firewall rule at the driver's current address.
        policy: The reconnection budget.
    """

    def __init__(
        self,
        *,
        target: str,
        command: Callable[[Path], Sequence[str]],
        directory: Path,
        probe: Probe,
        task_group: anyio.abc.TaskGroup,
        identity_check: IdentityCheck | None = None,
        before_reconnect: BeforeReconnect | None = None,
        policy: ReconnectPolicy = ReconnectPolicy(),
    ) -> None:
        self.target = target
        self._command = command
        self._directory = directory
        self._probe = probe
        self._task_group = task_group
        self._identity_check = identity_check
        self._before_reconnect = before_reconnect
        self._policy = policy
        self._current: TunnelGeneration | None = None
        self._job: _ReconnectJob | None = None
        self._processes: dict[int, anyio.abc.Process] = {}
        self._attempts = 0
        self._permanent: DockerConnectionLost | None = None
        self._closing = False
        self.daemon_id: str | None = None

    @property
    def current(self) -> TunnelGeneration | None:
        return self._current

    async def start(self) -> TunnelGeneration:
        """Open the first generation; raises `ContainerError` when it can't be established."""
        try:
            with anyio.fail_after(self._policy.attempt_timeout_s):
                self._current = await self._open()
        except _AttemptFailed as exc:
            raise ContainerError(f"could not connect to {self.target}: {exc}") from exc
        except TimeoutError as exc:
            raise ContainerError(
                f"could not connect to {self.target} within {self._policy.attempt_timeout_s}s"
            ) from exc
        return self._current

    async def admit(self) -> TunnelGeneration:
        """The current generation, waiting for a reconnection first if it was lost.

        The reconnection runs in the tunnel's own task, so a caller that gives up (its deadline
        passes, or it is cancelled) stops waiting without stopping the reconnection others wait
        on. Raises `DockerConnectionLost` (permanent) when the connection can't be re-established.
        """
        while True:
            if self._permanent is not None:
                raise self._permanent
            generation = self._current
            if generation is not None and generation.lost is None:
                return generation
            job = self._job
            if job is None:
                job = _ReconnectJob(scope=anyio.CancelScope(), done=anyio.Event())
                self._job = job
                self._task_group.start_soon(self._reconnect, job)
            await job.done.wait()

    async def aclose(self) -> None:
        """Fail anything still using the tunnel, stop any reconnection and wait for it to end,
        then stop the forwarders and remove their files; idempotent."""
        if self._closing:
            return
        self._closing = True
        closed = DockerConnectionLost(
            self.target, None, "the connection was closed", permanent=True
        )
        self._permanent = closed  # no new reconnection starts after this
        if self._current is not None:
            self._current.mark_lost(closed)
        with anyio.CancelScope(shield=True):
            if self._job is not None:
                self._job.scope.cancel()
                await self._job.done.wait()
            for process in list(self._processes.values()):
                await _terminate(process)
        shutil.rmtree(self._directory, ignore_errors=True)

    async def _reconnect(self, job: _ReconnectJob) -> None:
        """Replace the lost generation within the policy's wall-time budget, or make the loss
        permanent. Callers waiting in `admit` are woken either way. A job cancelled before its
        task starts (the tunnel was closed) does nothing."""
        policy = self._policy
        failures: list[str] = []
        try:
            if self._closing:
                return
            with job.scope:
                with anyio.move_on_after(policy.max_wall_s) as budget:
                    self._current = await self._attempt_until_connected(failures)
                if budget.cancelled_caught:
                    last = f": {failures[-1]}" if failures else ""
                    self._permanent = DockerConnectionLost(
                        self.target,
                        None,
                        f"could not reconnect within {policy.max_wall_s}s{last}",
                        permanent=True,
                    )
        except DockerConnectionLost:
            pass  # recorded in `self._permanent`
        finally:
            if self._job is job:
                self._job = None
            job.done.set()

    async def _attempt_until_connected(self, failures: list[str]) -> TunnelGeneration:
        policy = self._policy
        backoff = policy.initial_backoff_s
        for attempt in range(1, policy.max_attempts + 1):
            try:
                with anyio.fail_after(policy.attempt_timeout_s):
                    if self._before_reconnect is not None:
                        await self._before_reconnect()
                    generation = await self._open()
                logger.info("reconnected to %s as generation %d", self.target, generation.number)
                return generation
            except _AttemptFailed as exc:
                if exc.permanent:
                    self._permanent = DockerConnectionLost(
                        self.target, None, str(exc), permanent=True
                    )
                    raise self._permanent from exc
                failures.append(str(exc))
            except TimeoutError:
                failures.append(f"the attempt took longer than {policy.attempt_timeout_s}s")
            except Exception as exc:  # e.g. from `before_reconnect`: one failed attempt
                failures.append(f"{type(exc).__name__}: {exc}")
            if attempt < policy.max_attempts:
                await anyio.sleep(backoff)
                backoff = min(backoff * 2, policy.max_backoff_s)
        self._permanent = DockerConnectionLost(
            self.target,
            None,
            f"could not reconnect after {len(failures)} attempt(s): {failures[-1]}",
            permanent=True,
        )
        raise self._permanent

    async def _open(self) -> TunnelGeneration:
        """Start a forwarder and wait until its socket answers and passes the identity check."""
        self._attempts += 1
        number = self._attempts
        socket_path = self._directory / f"g{number}.sock"
        stderr_path = self._directory / f"g{number}.stderr"
        with stderr_path.open("wb") as stderr_file:
            process = await anyio.open_process(
                list(self._command(socket_path)),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
            )
        self._processes[number] = process
        generation = TunnelGeneration(number, socket_path, process.pid)
        exited = anyio.Event()
        admitted = False

        async def watch() -> None:
            await process.wait()
            self._processes.pop(number, None)
            exited.set()
            if admitted and not self._closing:
                reason = f"the tunnel process exited with status {process.returncode}"
                tail = _tail(stderr_path)
                generation.mark_lost(
                    DockerConnectionLost(
                        self.target, number, f"{reason}: {tail}" if tail else reason
                    )
                )

        self._task_group.start_soon(watch)
        try:
            daemon_id = await self._await_ready(generation, exited, stderr_path)
            if self._identity_check is not None:
                try:
                    await self._identity_check(generation.docker_host)
                except TargetMismatchError as exc:
                    raise _AttemptFailed(
                        f"the far end is not the expected target: {exc}", permanent=True
                    ) from exc
        except BaseException:
            with anyio.CancelScope(shield=True):
                await _terminate(process)
            raise
        if self.daemon_id is None:
            self.daemon_id = daemon_id
        elif daemon_id != self.daemon_id:
            # Not an identity check: clones restored from one snapshot share the daemon ID.
            logger.warning(
                "%s generation %d reports daemon ID %s, previously %s",
                self.target,
                number,
                daemon_id,
                self.daemon_id,
            )
        admitted = True
        if exited.is_set():  # it died between the probe and admission
            raise _AttemptFailed(
                f"the tunnel process exited: {_tail(stderr_path)}", permanent=False
            )
        return generation

    async def _await_ready(
        self, generation: TunnelGeneration, exited: anyio.Event, stderr_path: Path
    ) -> str:
        last_probe_error = "the socket never appeared"
        try:
            with anyio.fail_after(self._policy.connect_timeout_s):
                while True:
                    if exited.is_set():
                        tail = _tail(stderr_path)
                        permanent = any(marker in tail.lower() for marker in _PERMANENT_FAILURES)
                        raise _AttemptFailed(
                            f"the tunnel process exited: {tail or 'no output'}",
                            permanent=permanent,
                        )
                    if generation.socket_path.exists():
                        try:
                            return await self._probe(generation.docker_host)
                        except ContainerError as exc:
                            last_probe_error = str(exc)
                    await anyio.sleep(_POLL_INTERVAL_S)
        except TimeoutError as exc:
            raise _AttemptFailed(
                f"no answer within {self._policy.connect_timeout_s}s ({last_probe_error})",
                permanent=False,
            ) from exc


async def _terminate(process: anyio.abc.Process) -> None:
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        with anyio.move_on_after(5.0):
            await process.wait()
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
    await process.aclose()


def _tail(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text.strip()[-_STDERR_TAIL_CHARS:]
