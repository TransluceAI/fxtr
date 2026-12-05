"""In-memory fakes of the container, environment and provider protocols, for CI unit tests."""

import contextlib
import math
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import anyio.abc

from behaviors.rollouts.agents.containers import (
    Container,
    EnvironmentExpired,
    EnvironmentSpec,
    ExecResult,
    HostGatewayProxyPlacement,
    InContainerProxyPlacement,
    PreparedEnvironment,
    ProxyPlacement,
    ServiceExit,
)
from behaviors.rollouts.agents.containers.policy import AdmittedService

ExecHandler = Callable[[list[str]], ExecResult]

_OK = ExecResult(stdout="", stderr="", exit_code=0)


@dataclass
class FakeContainer:
    """Records exec calls and keeps an in-memory filesystem of uploaded files.

    Set `stream` to have `open_stream` hand out a preconfigured byte stream, for transport tests.
    """

    exec_handler: ExecHandler | None = None
    files: dict[str, bytes] = field(default_factory=dict[str, bytes])
    exec_calls: list[list[str]] = field(default_factory=list[list[str]])
    stream: anyio.abc.ByteStream | None = None
    open_stream_calls: list[tuple[list[str], dict[str, str] | None]] = field(
        default_factory=list[tuple[list[str], "dict[str, str] | None"]]
    )
    stopped: bool = False
    stop_error: Exception | None = None

    async def exec(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout_s: float | None = None,
    ) -> ExecResult:
        self.exec_calls.append(list(command))
        if self.exec_handler is not None:
            return self.exec_handler(command)
        return _OK

    async def open_stream(
        self, command: list[str], *, env: dict[str, str] | None = None
    ) -> anyio.abc.ByteStream:
        self.open_stream_calls.append((list(command), dict(env) if env is not None else None))
        if self.stream is None:
            raise NotImplementedError("FakeContainer has no stream configured")
        return self.stream

    async def upload(self, local: Path, remote: str) -> None:
        self.files[remote] = local.read_bytes()

    async def download(self, remote: str, local: Path) -> None:
        if remote not in self.files:
            raise FileNotFoundError(remote)
        local.write_bytes(self.files[remote])

    async def stop(self) -> None:
        self.stopped = True
        if self.stop_error is not None:
            raise self.stop_error


# Loopback both ways: unit tests run the "harness" on the host, so it reaches a loopback-bound
# proxy directly (and binding loopback avoids macOS firewall prompts).
LOOPBACK_PLACEMENT = HostGatewayProxyPlacement(
    host_from_container="127.0.0.1", bind_host="127.0.0.1"
)


@dataclass
class FakeEnvironment:
    """An in-memory `Environment` for orchestrator unit tests.

    One `FakeContainer` per service of the spec. A service named in `immediate_exits` has `watch`
    return that exit at the next checkpoint (a service that died); any other service's watch blocks
    until cancelled. `stop_error` makes teardown raise.
    """

    spec: EnvironmentSpec
    containers: dict[str, FakeContainer]
    immediate_exits: dict[str, ServiceExit] = field(default_factory=dict[str, ServiceExit])
    placement: ProxyPlacement = LOOPBACK_PLACEMENT
    stop_error: Exception | None = None
    stopped: bool = False
    started_services: list[str] = field(default_factory=list[str])
    _exits: dict[str, ServiceExit] = field(default_factory=dict[str, ServiceExit])

    @property
    def services(self) -> Mapping[str, Container]:
        return dict(self.containers)

    @property
    def image_ids(self) -> Mapping[str, str]:
        return {name: f"sha256:{name}" for name in self.containers}

    async def start_service(self, name: str) -> None:
        self.started_services.append(name)
        self.containers[name] = FakeContainer()

    async def stop_service(self, name: str) -> None:
        self._exits[name] = ServiceExit(service=name, exit_code=0, expected=True)

    async def watch(self, name: str) -> ServiceExit:
        if name in self._exits:
            return self._exits[name]
        if name in self.immediate_exits:
            await anyio.sleep(0)  # a checkpoint, so the watch never wins a race against setup
            self._exits[name] = self.immediate_exits[name]
            return self._exits[name]
        await anyio.sleep_forever()  # a healthy service: block until the supervisor is cancelled
        raise AssertionError("unreachable")

    def service_exit(self, name: str) -> ServiceExit | None:
        if name not in self.spec.compose.services:
            raise KeyError(name)
        return self._exits.get(name)

    def proxy_placement(self, name: str) -> ProxyPlacement:
        return self.placement

    async def stop(self) -> None:
        self.stopped = True
        if self.stop_error is not None:
            raise self.stop_error


@dataclass
class FakeProvider:
    """Hands out `FakeEnvironment`s and remembers them for assertions.

    Set `container` to hand out a preconfigured instance for the driven service (the spec's first
    startup service), e.g. one carrying an `exec_handler`; `containers` maps service names to
    preconfigured instances.
    """

    container: FakeContainer | None = None
    containers: dict[str, FakeContainer] = field(default_factory=dict[str, FakeContainer])
    build_error: Exception | None = None
    start_error: Exception | None = None
    stop_error: Exception | None = None
    immediate_exits: dict[str, ServiceExit] = field(default_factory=dict[str, ServiceExit])
    placement: ProxyPlacement = LOOPBACK_PLACEMENT
    built: list[EnvironmentSpec] = field(default_factory=list[EnvironmentSpec])
    specs: list[EnvironmentSpec] = field(default_factory=list[EnvironmentSpec])
    environments: list[FakeEnvironment] = field(default_factory=list[FakeEnvironment])
    # Like a leased host: the block is cancelled after this long and `EnvironmentExpired` raised.
    lifetime_s: float | None = None

    @property
    def environment_lifetime_s(self) -> float:
        return self.lifetime_s if self.lifetime_s is not None else math.inf

    async def prepare(self, spec: EnvironmentSpec) -> PreparedEnvironment:
        if self.build_error is not None:
            raise self.build_error
        self.built.append(spec)
        services = spec.compose.services
        return PreparedEnvironment(
            spec=spec,
            admitted={
                name: AdmittedService(cpus=2.0, memory_mb=4096, egress=None) for name in services
            },
            platform="linux/amd64",
            images={name: "sha256:" + "0" * 64 for name in services},
        )

    @contextlib.asynccontextmanager
    async def environment(
        self, prepared: PreparedEnvironment, *, may_exit: frozenset[str] = frozenset()
    ) -> AsyncIterator[FakeEnvironment]:
        lifetime = anyio.CancelScope(
            deadline=anyio.current_time() + self.lifetime_s
            if self.lifetime_s is not None
            else math.inf
        )
        with lifetime:
            environment = await self._start(prepared.spec)
            try:
                yield environment
            finally:
                with anyio.CancelScope(shield=True):
                    await environment.stop()
        if lifetime.cancelled_caught:
            raise EnvironmentExpired(f"the environment's {self.lifetime_s}s lifetime ran out")

    async def _start(self, spec: EnvironmentSpec) -> FakeEnvironment:
        if self.start_error is not None:
            raise self.start_error
        self.specs.append(spec)
        containers: dict[str, FakeContainer] = {}
        for index, name in enumerate(spec.compose.startup_services()):
            if name in self.containers:
                containers[name] = self.containers[name]
            elif index == 0 and self.container is not None:
                containers[name] = self.container
            else:
                containers[name] = FakeContainer()
        environment = FakeEnvironment(
            spec=spec,
            containers=containers,
            immediate_exits=dict(self.immediate_exits),
            placement=self.placement,
            stop_error=self.stop_error,
        )
        self.environments.append(environment)
        return environment

    @property
    def started(self) -> list[FakeContainer]:
        """The driven container of every environment started, in order."""
        return [env.containers[env.spec.compose.startup_services()[0]] for env in self.environments]


__all__ = [
    "LOOPBACK_PLACEMENT",
    "ExecHandler",
    "FakeContainer",
    "FakeEnvironment",
    "FakeProvider",
    "InContainerProxyPlacement",
]
