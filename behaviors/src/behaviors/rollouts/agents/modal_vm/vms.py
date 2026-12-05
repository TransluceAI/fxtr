"""Modal VM sandboxes running a Docker daemon, in Modal's own terms.

`ModalVms` is one Modal app's VM sandboxes (`runtime="vm"`). `boot` creates one whose entrypoint
is `dockerd`, waits until the daemon answers its readiness probe, and terminates it when the
block exits, also when the block is cancelled. For the duration of the block it sends the VM
heartbeats, and the VM ends itself when they stop for `driver_timeout_s` (`driver_watch.py`),
so a VM whose driver was killed does not run on to its timeout. A `ModalVm` runs commands as
root (`exec`), opens a
connection to its daemon over exec streams (`docker_connection`, see `forwarder.py`), captures
its filesystem as an image new sandboxes boot from (`snapshot`), and says how it finished
(`finished`).

Everything here is said in Modal's vocabulary: CPU and memory as a reservation and a limit,
`block_network` and the outbound CIDR and domain allowlists, a sandbox `timeout`, tags, image
IDs. The host layer's adapter (`hosts.py`) turns a `HostRequest` into these.

Every call into Modal's client runs in a worker thread, on its blocking interface.
"""

import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

import anyio
import anyio.to_thread

from behaviors.rollouts.agents.containers.compose_cli import DockerConnection
from behaviors.rollouts.agents.containers.errors import ContainerError
from behaviors.rollouts.agents.containers.interfaces import ExecResult
from behaviors.rollouts.agents.driver_watch import (
    DEFAULT_DRIVER_TIMEOUT_S,
    HEARTBEAT_FILE,
    check_timeout,
    kept_alive,
)
from behaviors.rollouts.agents.modal_vm.forwarder import exec_docker_connection
from behaviors.rollouts.agents.modal_vm.image import READINESS_COMMAND, dockerd_command, host_image

if TYPE_CHECKING:
    import modal

logger = logging.getLogger(__name__)

# The longest `timeout` Modal gives a sandbox.
MAX_TIMEOUT_S = 24 * 3600.0
# A VM's root disk, as the guest sees it. Not configurable.
DISK_GB = 504
# An exec that ends with this code may not have ended at all: it is also what an exec returns
# when its sandbox is terminated under it.
_EXIT_SANDBOX_GONE = 128
_SNAPSHOT_TIMEOUT_S = 300


class ModalVmError(ContainerError):
    """A VM sandbox could not be created, used or ended."""


async def call[T](function: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """Run one blocking call into Modal's client in a worker thread. A cancelled caller stops
    waiting for it; the call itself runs on, its result dropped."""
    return await anyio.to_thread.run_sync(lambda: function(*args, **kwargs), abandon_on_cancel=True)


async def call_settled[T](function: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """`call`, except that a cancelled caller waits for the call to finish: for a call that
    creates or ends something, whose outcome must be known to whoever cleans up."""
    return await anyio.to_thread.run_sync(lambda: function(*args, **kwargs))


@dataclass(frozen=True)
class VmFinish:
    """How a sandbox finished.

    Attributes:
        exit_code: Its entrypoint's exit code, as `Sandbox.poll` returns it.
        status: The status Modal recorded (`TIMEOUT`, `TERMINATED`, `SUCCESS`, `FAILURE`, ...),
            or "" when it can't be read.
        message: What Modal said with it, if anything.
    """

    exit_code: int
    status: str
    message: str

    def describe(self) -> str:
        return ": ".join(part for part in (self.status, self.message) if part) or (
            f"exit code {self.exit_code}"
        )


def _status(sandbox: "modal.Sandbox") -> tuple[str, str]:
    """A finished sandbox's status name and message, from the result its client keeps. The
    public interface gives only an exit code and two exceptions, which can't tell an idle
    timeout from a clean exit, so this reads the result itself; ("", "") if it isn't there."""
    try:
        from modal_proto import api_pb2

        original = next(
            value for name, value in vars(sandbox).items() if name.startswith("_sync_original")
        )
        result = original._impl.result
        name = api_pb2.GenericResult.GenericStatus.Name(result.status)
        return name.removeprefix("GENERIC_STATUS_"), str(result.exception)
    except Exception:  # an internal layout this wasn't written against
        return "", ""


def finish_of(sandbox: "modal.Sandbox") -> VmFinish | None:
    """How the sandbox finished, or None while it runs. Blocking."""
    exit_code = sandbox.poll()
    if exit_code is None:
        return None
    status, message = _status(sandbox)
    return VmFinish(exit_code, status, message)


@dataclass(frozen=True)
class ModalVm:
    """A running VM sandbox whose entrypoint is `dockerd`, from `ModalVms.boot`."""

    sandbox: "modal.Sandbox"

    @property
    def id(self) -> str:
        return self.sandbox.object_id

    async def exec(
        self, command: Sequence[str], *, timeout_s: float = 300.0, input: bytes | None = None
    ) -> ExecResult:
        """Run a command in the VM as root, with `input` as its stdin. Raises `ModalVmError`
        when the sandbox stopped under it."""

        def run() -> ExecResult:
            process = self.sandbox.exec(*command, timeout=int(timeout_s), text=False)
            if input is not None:
                process.stdin.write(input)
            process.stdin.write_eof()
            process.stdin.drain()
            stdout, stderr = process.stdout.read(), process.stderr.read()
            exit_code = process.wait()
            if exit_code == _EXIT_SANDBOX_GONE and self.sandbox.poll() is not None:
                raise ModalVmError(f"VM sandbox {self.id} stopped while `{command[0]}` ran on it")
            return ExecResult(
                stdout=stdout.decode(errors="replace"),
                stderr=stderr.decode(errors="replace"),
                exit_code=exit_code,
            )

        return await call(run)

    def docker_connection(self) -> AbstractAsyncContextManager[DockerConnection]:
        """A connection to the VM's daemon over exec streams, which work whatever its network."""
        return exec_docker_connection(self.id)

    async def snapshot(self, *, ttl_s: int | None = None) -> str:
        """Capture the VM's filesystem, `/var/lib/docker` included, as an image; returns its ID.
        Modal deletes it after `ttl_s` (None: kept until removed)."""
        await self.exec(["sync"], timeout_s=60.0)
        image = await call_settled(
            self.sandbox.snapshot_filesystem, timeout=_SNAPSHOT_TIMEOUT_S, ttl=ttl_s
        )
        return image.object_id

    async def finished(self) -> VmFinish | None:
        """How the sandbox finished, or None while it runs."""
        return await call(finish_of, self.sandbox)


@dataclass(frozen=True)
class ModalVms:
    """The VM sandboxes of one Modal app.

    It authenticates as Modal's client does (`MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`, or the
    Modal configuration file).

    Attributes:
        app_name: The Modal app the sandboxes belong to, created if it doesn't exist.
        environment_name: The Modal environment, or None for the configured default.
        ready_timeout_s: How long a new VM's daemon may take to answer.
    """

    app_name: str = "behaviors-docker-hosts"
    environment_name: str | None = None
    ready_timeout_s: float = 300.0
    _cache: dict[str, Any] = field(default_factory=dict[str, Any], repr=False, compare=False)

    def _app(self) -> "modal.App":
        """The app, looked up once. Blocking."""
        import modal

        if "app" not in self._cache:
            self._cache["app"] = modal.App.lookup(
                self.app_name, create_if_missing=True, environment_name=self.environment_name
            )
        return self._cache["app"]

    @contextlib.asynccontextmanager
    async def boot(
        self,
        *,
        image: "modal.Image | str | None",
        cpu: tuple[float, float],
        memory_mb: tuple[int, int],
        timeout_s: int,
        block_network: bool = False,
        outbound_cidr_allowlist: Sequence[str] | None = None,
        outbound_domain_allowlist: Sequence[str] | None = None,
        tags: Mapping[str, str] | None = None,
        volumes: "Mapping[str, modal.Volume] | None" = None,
        driver_timeout_s: float | None = DEFAULT_DRIVER_TIMEOUT_S,
    ) -> AsyncIterator[ModalVm]:
        """A VM sandbox running `dockerd`, for the duration of the block, its daemon answering.

        Args:
            image: The image to boot: an image, an image ID (from `ModalVm.snapshot`), or None
                for `image.host_image`.
            cpu: Modal's `(request, limit)` pair; a single number would be a reservation the
                sandbox may exceed.
            memory_mb: Likewise, in MiB.
            timeout_s: When Modal ends the sandbox, whatever the driver does; at most
                `MAX_TIMEOUT_S`.
            block_network: No network interface at all.
            outbound_cidr_allowlist: The only addresses the sandbox may reach (Modal's resolver
                still answers), or None for no restriction by address.
            outbound_domain_allowlist: The only names the sandbox may reach besides those
                addresses: Modal lets through a TLS connection to port 443 whose server name
                is listed (`*.example.com` for a domain and the names under it), and connects
                it to the name's own address, wherever the sandbox aimed it. None for no names.
            tags: Modal tags on the sandbox, for people listing them.
            volumes: Modal Volumes to mount, by path in the VM (`Volume.read_only()` for a
                read-only mount). A mount works with the network blocked too.
            driver_timeout_s: How long the VM outlives a driver it has stopped hearing from
                (the block sends it heartbeats), or None to leave it to `timeout_s`.

        Raises `ModalVmError` when the sandbox can't be created or its daemon doesn't answer.
        The sandbox is terminated on the way out, also when the block is cancelled.
        """
        import modal

        check_timeout(driver_timeout_s)
        command = dockerd_command(
            driver_timeout_s=driver_timeout_s,
            first_heartbeat_s=self.ready_timeout_s + (driver_timeout_s or 0),
        )
        if image is None:
            image = host_image()
        elif isinstance(image, str):
            image = modal.Image.from_id(image)
        network: dict[str, Any] = {}
        if block_network:
            network["block_network"] = True
        if outbound_cidr_allowlist is not None:
            network["outbound_cidr_allowlist"] = list(outbound_cidr_allowlist)
        if outbound_domain_allowlist is not None:
            network["outbound_domain_allowlist"] = list(outbound_domain_allowlist)
        created: list[Any] = []

        def create() -> None:
            created.append(
                modal.Sandbox.create(
                    *command,
                    app=self._app(),
                    image=image,
                    runtime="vm",
                    timeout=timeout_s,
                    cpu=cpu,
                    memory=memory_mb,
                    tags=dict(tags or {}),
                    volumes=cast(Any, dict(volumes or {})),
                    readiness_probe=modal.Probe.with_exec(*READINESS_COMMAND, interval_ms=500),
                    **network,
                )
            )

        try:
            try:
                await call_settled(create)
            except Exception as exc:
                raise ModalVmError(
                    f"modal could not create a VM sandbox: {type(exc).__name__}: {exc}"
                ) from exc
            vm = ModalVm(created[0])
            try:
                await call(vm.sandbox.wait_until_ready, timeout=int(self.ready_timeout_s))
            except Exception as exc:
                finish = await vm.finished()
                why = f" (it stopped: {finish.describe()})" if finish is not None else ""
                raise ModalVmError(
                    f"VM sandbox {vm.id}'s Docker daemon did not become ready{why}: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc

            async def beat() -> None:
                touched = await vm.exec(["touch", HEARTBEAT_FILE], timeout_s=30.0)
                if touched.exit_code != 0:
                    raise ModalVmError(f"the heartbeat exited with code {touched.exit_code}")

            async with kept_alive(beat, timeout_s=driver_timeout_s):
                yield vm
        finally:
            with anyio.CancelScope(shield=True):
                for sandbox in created:
                    try:
                        await call_settled(sandbox.terminate)
                    except Exception as exc:  # Modal ends it at its timeout whatever happens here
                        logger.warning(
                            "could not terminate VM sandbox %s (its timeout will): %s",
                            sandbox.object_id,
                            exc,
                        )

    async def finished(self, sandbox_id: str) -> VmFinish | None:
        """How the sandbox `sandbox_id` finished, or None while it runs."""
        import modal

        return await call(lambda: finish_of(modal.Sandbox.from_id(sandbox_id)))
