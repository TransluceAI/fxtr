"""An in-memory `HostProvider`, for tests of the host layer that need no compute provider.

`FakeHosts` logs every step it is asked for, in order, so a test can assert the layer's nesting
and its teardown. Its limits are a field, so a test can stand in for a provider that offers less.
"""

import contextlib
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from behaviors.rollouts.agents.containers import DockerConnection, EgressRelay, ExecResult
from behaviors.rollouts.agents.hosts import (
    HostImage,
    HostLimits,
    HostRequest,
    HostStop,
    NetworkGap,
    check_request,
)

FAKE_LIMITS = HostLimits(
    provider="fake",
    platform="linux/amd64",
    max_lifetime_s=24 * 3600.0,
    teardown_reserve_s=60.0,
    max_cpus=8,
    max_memory_mb=32768,
    max_disk_gb=500,
    networks={
        "open": frozenset(),
        "blocked": frozenset(),
        "allowlist": frozenset({NetworkGap.PROVIDER_DNS}),
    },
    snapshots=True,
)


@dataclass
class FakeHost:
    id: str
    request: HostRequest
    log: list[str]
    expires_at: datetime
    egress_relay: EgressRelay | None = None

    async def run(
        self, command: Sequence[str], *, timeout_s: float = 300.0, input: bytes | None = None
    ) -> ExecResult:
        self.log.append(f"run {' '.join(command)}")
        return ExecResult("", "", 0)

    @contextlib.asynccontextmanager
    async def docker_connection(self) -> AsyncIterator[DockerConnection]:
        self.log.append(f"connect {self.id}")
        try:
            yield DockerConnection()
        finally:
            self.log.append(f"disconnect {self.id}")

    async def snapshot(self, *, keep_s: float | None = None) -> HostImage:
        self.log.append(f"snapshot {self.id}")
        expires_at = datetime.now(UTC) + timedelta(seconds=keep_s) if keep_s is not None else None
        return HostImage("fake", f"image-of-{self.id}", expires_at)


@dataclass
class FakeHosts:
    limits: HostLimits = FAKE_LIMITS
    log: list[str] = field(default_factory=list[str])
    requests: list[HostRequest] = field(default_factory=list[HostRequest])
    stops: dict[str, HostStop] = field(default_factory=dict[str, HostStop])
    egress_relay: EgressRelay | None = None

    @contextlib.asynccontextmanager
    async def host(self, request: HostRequest) -> AsyncIterator[FakeHost]:
        check_request(self.limits, request)
        self.requests.append(request)
        host = FakeHost(
            f"host-{len(self.requests)}",
            request,
            self.log,
            datetime.now(UTC) + timedelta(seconds=request.lifetime_s),
            self.egress_relay if request.network.kind == "allowlist" else None,
        )
        image = request.image.reference if request.image is not None else "base"
        self.log.append(f"host {host.id} {request.network.kind} from {image}")
        try:
            yield host
        finally:
            self.log.append(f"terminate {host.id}")

    async def stop(self, host_id: str) -> HostStop | None:
        self.log.append(f"stop? {host_id}")
        return self.stops.get(host_id)
