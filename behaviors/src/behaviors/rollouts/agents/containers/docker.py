"""Local Docker container provider: compose-defined environments over the `docker` CLI.

Uses the CLI rather than a daemon-API client library: `docker exec -i` gives the long-lived
bidirectional byte streams the stdio interaction channels need, and `docker compose` owns
service creation, startup ordering and teardown.

Lifecycle of one environment:

1. `build`: admit the spec against the provider's policy, then for every `build:` service whose
   content-addressed tag is absent, `docker build` it, and for every `x-layer` build the layer on
   top of the service's image; pull every pinned `image:` (the egress sidecar's included) that is
   not local. Every build runs under the source policy in `build_policy.py`, and the first use in
   a process checks that the builder enforces it. Nothing is fetched at `up`.
2. `start`: pre-create the author's internal networks (isolated gateway mode, so nothing on them
   can reach the host through the bridge), render the overlay (`overlay.py`) with their CIDRs,
   and run one `docker compose up -d`. Readiness is then judged here, not by compose's `--wait`:
   every service that must stay up is `running` (and `healthy` where it has a healthcheck); a
   `may_exit` service is satisfied once running or exited 0. One deadline covers the `up`
   command and the poll, because `up -d` blocks on `depends_on` conditions that may never come.
3. `stop`: `docker compose --profile '*' down --remove-orphans --volumes`, force-remove anything
   still labeled with the project, remove the pre-created networks, delete the project directory.

Requirements, checked once at first use: Docker CLI with the compose plugin (v2.24+), BuildKit,
and a daemon new enough for isolated gateway mode (Docker 28+).
"""

import contextlib
import hashlib
import json
import logging
import posixpath
import re
import shutil
import tempfile
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

import anyio
import anyio.abc
import yaml

from behaviors.rollouts.agents.containers.build_policy import (
    BUILD_POLICY_VERSION,
    DOCKERFILE_FRONTEND,
    POLICY_ENV_VAR,
    denied_source,
    frontend_build_args,
    layer_dockerfile,
    source_policy,
)
from behaviors.rollouts.agents.containers.compose_cli import (
    DockerCommandError,
    DockerConnection,
    compose_args,
    default_connection,
)
from behaviors.rollouts.agents.containers.egress import (
    EGRESS_SIDECAR_IMAGE,
    EgressRelay,
    render_direct_host_gateway_rule,
)
from behaviors.rollouts.agents.containers.errors import (
    ContainerError,
    EnvironmentSpecError,
    ExecTimeoutError,
    ServiceStartError,
    UnsupportedCapabilityError,
)
from behaviors.rollouts.agents.containers.interfaces import (
    Container,
    ExecResult,
    HostGatewayProxyPlacement,
    InContainerProxyPlacement,
    ProxyPlacement,
    ServiceExit,
)
from behaviors.rollouts.agents.containers.overlay import (
    OverlayOptions,
    external_network_name,
    render_overlay,
    sidecar_name,
)
from behaviors.rollouts.agents.containers.policy import AdmittedService, ProviderPolicy, admit
from behaviors.rollouts.agents.containers.prepared import PreparedEnvironment
from behaviors.rollouts.agents.containers.spec import (
    BuildDefinition,
    EnvironmentSpec,
    ServiceDefinition,
    build_content_hash,
)
from behaviors.rollouts.agents.failures import AgentRunFailureKind

logger = logging.getLogger(__name__)

# How local Docker containers reach a host-listening server under the host-gateway placement.
_HOST_GATEWAY_HOSTNAME = "host.docker.internal"

ProxyPlacementMode = Literal["in_container", "host_gateway"]

_IMAGE_REPOSITORY = "agent-env"
# The build canary: a pinned image the provider needs anyway, and an unpinned reference that must
# be refused before anything is resolved (so it is never pulled).
_CANARY_TAG = f"{_IMAGE_REPOSITORY}:policy-canary"
_CANARY_UNPINNED_IMAGE = "busybox:latest"
_MIN_DOCKER_MAJOR = 28
_MIN_COMPOSE_VERSION = (2, 24)
_READINESS_POLL_INTERVAL_S = 0.5
_LOG_TAIL_LINES = 50
_MAX_LOG_CHARS = 2000
_DOWN_TIMEOUT_S = 180.0
_PROJECT_LABEL = "com.docker.compose.project"
# Limits for every generated sidecar. gost relays one service's TCP egress and nft does the rest
# in the kernel; neither needs anything like a workload's allocation.
_SIDECAR_CPUS = 1.0
_SIDECAR_MEMORY_MB = 256

# A command run with a timeout carries a one-off token in its environment. Killing the local
# `docker exec` client on timeout does not end the command in the container, so the token is what
# lets the provider find and kill it afterwards, and everything it started: every descendant that
# inherited its environment shows the token in `/proc/<pid>/environ`, whoever its parent is now
# (a daemonized grandchild included). This is best-effort cleanup that leaves the container
# running, a deliberate contract: the command's timeout is the command's, not the service's. It
# kills as it finds and rescans a bounded number of times, so children forked during a pass are
# caught by the next; a command that keeps forking faster than that, starts processes with a
# scrubbed environment, or makes them unreadable can outlast it, so even a clean pass only means
# no tagged process was left, and the error says exactly that. The same cleanup runs when the
# caller cancels a tagged exec: to the process in the container, a cancellation and a timeout are
# the same event. Ending the whole container (or a cgroup per exec) would be the stronger
# guarantee, at the cost of the service's other work.
_EXEC_TOKEN_VARIABLE = "EXEC_TOKEN"
_KILL_MARKED_TIMEOUT_S = 30.0
_KILL_MARKED_PASSES = 10
_KILL_MARKED_INCOMPLETE = 2  # the script's exit status when something may have survived
_KILL_MARKED_NO_TOOLS = 3  # the image lacks `tr` or `grep`
# POSIX sh: `$1` is the variable name, `$2` the token. Only this user's processes are readable
# (and killable) when the command ran as a non-root user, which is all it needs. A pass that finds
# nothing ends the loop; a kill that fails on a process still present, or processes still
# appearing after the last pass, are reported through the exit status.
_KILL_MARKED_SCRIPT = """\
command -v tr >/dev/null 2>&1 && command -v grep >/dev/null 2>&1 || exit 3
pass=0
failed=0
while [ "$pass" -lt @PASSES@ ]; do
  pass=$((pass + 1))
  found=0
  for f in /proc/[0-9]*/environ; do
    [ -r "$f" ] || continue
    if tr '\\000' '\\n' < "$f" 2>/dev/null | grep -qx "$1=$2"; then
      p=${f#/proc/}; p=${p%/environ}
      [ "$p" = "$$" ] && continue
      if kill -9 "$p" 2>/dev/null; then found=1; elif [ -d "/proc/$p" ]; then failed=1; fi
    fi
  done
  if [ "$found" -eq 0 ]; then
    [ "$failed" -eq 0 ] && exit 0
    exit 2
  fi
done
exit 2
""".replace("@PASSES@", str(_KILL_MARKED_PASSES))


def _version_tuple(text: str) -> tuple[int, ...]:
    match = re.search(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", text)
    if match is None:
        return ()
    return tuple(int(group) for group in match.groups() if group is not None)


async def _ensure_requirements(connection: DockerConnection) -> None:
    """Check the daemon's toolchain once per connection; raises `ContainerError` when it fails."""
    if connection.requirements_checked:
        return
    exit_code, server, stderr = await connection.run(
        ["version", "--format", "{{.Server.Version}}"], timeout_s=60.0
    )
    if exit_code != 0:
        raise ContainerError(f"the Docker daemon is not reachable: {stderr.strip()}")
    server_version = _version_tuple(server)
    if not server_version or server_version[0] < _MIN_DOCKER_MAJOR:
        raise ContainerError(
            f"Docker {server.strip()} is too old: isolated-gateway internal networks need "
            f"Docker {_MIN_DOCKER_MAJOR}+"
        )
    exit_code, compose, stderr = await connection.run(
        ["compose", "version", "--short"], timeout_s=60.0
    )
    if exit_code != 0:
        raise ContainerError(f"the docker compose plugin is not installed: {stderr.strip()}")
    if _version_tuple(compose)[:2] < _MIN_COMPOSE_VERSION:
        raise ContainerError(
            f"docker compose {compose.strip()} is too old; "
            f"{'.'.join(map(str, _MIN_COMPOSE_VERSION))}+ is required"
        )
    exit_code, _, stderr = await connection.run(["buildx", "version"], timeout_s=60.0)
    if exit_code != 0:
        raise ContainerError(f"BuildKit (docker buildx) is not available: {stderr.strip()}")
    connection.requirements_checked = True


async def _ensure_policy_enforced(connection: DockerConnection) -> None:
    """Run the build-policy canary once per connection, before the first image build. Starting
    cached images needs no builder, so this is not part of `_ensure_requirements`."""
    if connection.policy_enforced:
        return
    await _check_build_policy_enforcement(connection)
    connection.policy_enforced = True


async def _check_build_policy_enforcement(connection: DockerConnection) -> None:
    """The builder must honor the source policy, or nothing the policy promises holds: a pinned
    one-line build must succeed and an unpinned one must fail with the policy's own denial. The
    pinned base is the frontend image itself, which the build fetches anyway."""
    with tempfile.TemporaryDirectory(prefix="build-canary-") as tmp:
        root = Path(tmp)
        policy = root / "source-policy.json"
        policy.write_text(json.dumps(source_policy()))
        env = {POLICY_ENV_VAR: str(policy)}
        pinned = root / "pinned"
        pinned.mkdir()
        (pinned / "Dockerfile").write_text(f"FROM {DOCKERFILE_FRONTEND}\n")
        exit_code, _, stderr = await connection.run(
            ["build", *frontend_build_args(), "--tag", _CANARY_TAG, str(pinned)],
            timeout_s=600.0,
            extra_env=env,
        )
        if exit_code != 0:
            raise ContainerError(
                "the build canary (a pinned FROM under the source policy) failed, so builds "
                f"cannot be trusted: {stderr.strip()[-_MAX_LOG_CHARS:]}",
                kind=AgentRunFailureKind.IMAGE_BUILD_FAILED,
            )
        unpinned = root / "unpinned"
        unpinned.mkdir()
        (unpinned / "Dockerfile").write_text(f"FROM {_CANARY_UNPINNED_IMAGE}\n")
        exit_code, _, stderr = await connection.run(
            ["build", *frontend_build_args(), str(unpinned)], timeout_s=600.0, extra_env=env
        )
        if exit_code == 0 or denied_source(stderr) is None:
            raise ContainerError(
                "this Docker builder does not enforce BuildKit source policies "
                f"({POLICY_ENV_VAR}): an unpinned FROM was not refused, so nothing would pin the "
                "images a spec builds from; refusing to build",
                kind=AgentRunFailureKind.IMAGE_BUILD_FAILED,
            )


async def _platform(connection: DockerConnection) -> str:
    if connection.platform is None:
        output = await connection.check(
            ["version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"], timeout_s=60.0
        )
        connection.platform = output.strip()
    return connection.platform


def image_tag(spec: EnvironmentSpec, build: BuildDefinition, platform: str) -> str:
    """The content-addressed local tag of a `build:` service's image on `platform`.

    The hash covers the Dockerfile, the context files, the build arguments, the target, the
    platform, and the build policy and frontend the image was built under, so identical builds
    share one image across rollouts and different builds never collide. It is a recipe identity,
    not an artifact digest: the built image's id is recorded on the run result separately.
    """
    digest = hashlib.sha256(
        f"{build_content_hash(spec, build)}\0{platform}\0{BUILD_POLICY_VERSION}\0"
        f"{DOCKERFILE_FRONTEND}".encode()
    ).hexdigest()
    return f"{_IMAGE_REPOSITORY}:{digest}"


def layer_tag(base: str, spec: EnvironmentSpec, layer: BuildDefinition, platform: str) -> str:
    """The tag of a service's `x-layer` built on top of `base` (a built tag or a pinned image)."""
    digest = hashlib.sha256(
        f"layer\0{base}\0{build_content_hash(spec, layer)}\0{platform}\0{BUILD_POLICY_VERSION}\0"
        f"{DOCKERFILE_FRONTEND}".encode()
    ).hexdigest()
    return f"{_IMAGE_REPOSITORY}:{digest}"


def service_images(spec: EnvironmentSpec, platform: str) -> dict[str, str]:
    """The image each service runs: its pinned `image:`, its built tag, or its layered tag."""
    images: dict[str, str] = {}
    for name, service in spec.compose.services.items():
        if service.build is not None:
            base = image_tag(spec, service.build, platform)
        else:
            assert service.image is not None
            base = service.image
        images[name] = (
            layer_tag(base, spec, service.layer, platform) if service.layer is not None else base
        )
    return images


async def _images_present(connection: DockerConnection, references: Iterable[str]) -> bool:
    """Whether the daemon has every listed image (one CLI call for all of them)."""
    listed = sorted(set(references))
    if not listed:
        return True
    exit_code, _, _ = await connection.run(["image", "inspect", *listed], timeout_s=60.0)
    return exit_code == 0


def sidecar_images(admitted: Mapping[str, AdmittedService]) -> set[str]:
    """The provider's own images an environment runs: the egress sidecar's, where it is used."""
    if any(grant.egress is not None for grant in admitted.values()):
        return {EGRESS_SIDECAR_IMAGE}
    return set()


def _write_tree(files: Mapping[str, bytes], root: Path) -> None:
    for path, data in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


async def _remove_network(connection: DockerConnection, name: str) -> None:
    """Remove a docker network; tolerates it already being gone."""
    exit_code, _, stderr = await connection.run(["network", "rm", name], timeout_s=60.0)
    if exit_code != 0 and "not found" not in stderr.lower():
        raise DockerCommandError(["docker", "network", "rm", name], exit_code, stderr)


async def _network_ipv4_cidr(connection: DockerConnection, network: str) -> str:
    """The network's single IPv4 subnet, enforcing the containment preconditions.

    Rejects an IPv6-enabled network and anything but exactly one IPv4 subnet, so the rendered
    ruleset can't silently under-cover the network.
    """
    raw = await connection.check(["network", "inspect", network], timeout_s=60.0)
    data = json.loads(raw)[0]
    if data.get("EnableIPv6"):
        raise UnsupportedCapabilityError(
            f"network {network} has IPv6 enabled; the egress ruleset covers IPv4 only"
        )
    ipv4 = [
        entry
        for entry in data.get("IPAM", {}).get("Config", [])
        if entry.get("Subnet") and ":" not in entry["Subnet"]
    ]
    if len(ipv4) != 1:
        raise ContainerError(
            f"network {network} must have exactly one IPv4 subnet, found {len(ipv4)}"
        )
    return str(ipv4[0]["Subnet"])


@dataclass(frozen=True)
class DockerContainer:
    """A running Docker container: one service of a `DockerEnvironment`."""

    container_id: str
    name: str
    connection: DockerConnection = field(default_factory=default_connection)

    async def exec(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout_s: float | None = None,
    ) -> ExecResult:
        """Run a command to completion via `docker exec`.

        The exit code is the command's own, except that docker reserves 125-127 for its own
        failures (e.g. 126 command not invokable, 127 command not found). When a command run
        with `timeout_s` times out or its caller is cancelled, the command and everything it
        started are killed in the container as far as that can be done from outside (found by
        the `EXEC_TOKEN` variable the command was given for that purpose; the image needs `sh`,
        `tr` and `grep` for this). On timeout `ExecTimeoutError` then says what the cleanup
        established: that no tagged process was left, or why it may still be running. The
        container itself keeps running.
        """
        args = ["exec"]
        if cwd is not None:
            args += ["--workdir", cwd]
        for key, value in (env or {}).items():
            args += ["--env", f"{key}={value}"]
        token = uuid.uuid4().hex if timeout_s is not None else None
        if token is not None:
            args += ["--env", f"{_EXEC_TOKEN_VARIABLE}={token}"]
        if user is not None:
            args += ["--user", user]
        args += [self.container_id, *command]
        try:
            exit_code, stdout, stderr = await self.connection.run(args, timeout_s=timeout_s)
        except TimeoutError as exc:
            assert token is not None
            outcome = await self._clean_up_after(token, user, f"the timed-out command {command}")
            raise ExecTimeoutError(
                f"command {command} exceeded timeout of {timeout_s}s; {outcome}"
            ) from exc
        except anyio.get_cancelled_exc_class():
            # The caller gave up on the command; the process in the container does not know.
            if token is not None:
                await self._clean_up_after(token, user, f"the cancelled command {command}")
            raise
        return ExecResult(stdout=stdout, stderr=stderr, exit_code=exit_code)

    async def _clean_up_after(self, token: str, user: str | None, what: str) -> str:
        """Run the shielded cleanup for a tagged command that is no longer waited on; returns a
        sentence saying what it established, and warns when that is less than a clean pass."""
        problem: str | None = None
        with anyio.CancelScope(shield=True):
            problem = await self._kill_marked(token, user)
        if problem is None:
            return "best-effort cleanup found no tagged process left in the container"
        logger.warning("%s in %s may still be running: %s", what, self.name, problem)
        return f"it may still be running: {problem}"

    async def _kill_marked(self, token: str, user: str | None) -> str | None:
        """Kill every process in the container whose environment carries `token`. Returns None
        when the cleanup found nothing left, else what stood in its way."""
        args = ["exec"]
        if user is not None:
            args += ["--user", user]
        args += [
            self.container_id,
            "sh",
            "-c",
            _KILL_MARKED_SCRIPT,
            "sh",
            _EXEC_TOKEN_VARIABLE,
            token,
        ]
        try:
            exit_code, _, stderr = await self.connection.run(args, timeout_s=_KILL_MARKED_TIMEOUT_S)
        except (TimeoutError, ContainerError) as exc:
            return f"the cleanup could not run: {exc}"
        if exit_code == 0:
            return None
        if exit_code == _KILL_MARKED_NO_TOOLS:
            return "the image lacks `tr` or `grep`, which the cleanup needs"
        if exit_code == _KILL_MARKED_INCOMPLETE:
            return (
                f"processes were still appearing or could not be killed after "
                f"{_KILL_MARKED_PASSES} cleanup passes"
            )
        return f"the cleanup exited {exit_code}: {stderr.strip()[-_MAX_LOG_CHARS:]}"

    async def open_stream(
        self, command: list[str], *, env: dict[str, str] | None = None
    ) -> anyio.abc.ByteStream:
        """Open a long-lived bidirectional stream to a command via `docker exec -i`."""
        args = ["exec", "--interactive"]
        for key, value in (env or {}).items():
            args += ["--env", f"{key}={value}"]
        args += [self.container_id, *command]
        return await self.connection.open_process(args)

    async def upload(self, local: Path, remote: str) -> None:
        parent = posixpath.dirname(remote)
        if parent:
            result = await self.exec(["mkdir", "-p", parent])
            if result.exit_code != 0:
                raise ContainerError(f"mkdir -p {parent} failed: {result.stderr.strip()}")
        await self.connection.check(["cp", str(local), f"{self.container_id}:{remote}"])

    async def download(self, remote: str, local: Path) -> None:
        exit_code, _, stderr = await self.connection.run(
            ["cp", f"{self.container_id}:{remote}", str(local)]
        )
        if exit_code != 0:
            lowered = stderr.lower()
            if "could not find the file" in lowered or "no such file" in lowered:
                raise FileNotFoundError(f"{remote} does not exist in container {self.name}")
            raise DockerCommandError(["docker", "cp"], exit_code, stderr)

    async def stop(self) -> None:
        """Force-remove the container; tolerates it already being gone."""
        exit_code, _, stderr = await self.connection.run(["rm", "--force", self.container_id])
        if exit_code != 0 and "no such container" not in stderr.lower():
            raise DockerCommandError(["docker", "rm", "--force"], exit_code, stderr)


@dataclass(frozen=True)
class _PsRow:
    service: str
    state: str
    health: str
    exit_code: int
    container_id: str
    name: str


def _parse_ps(output: str) -> dict[str, _PsRow]:
    """`docker compose ps -a --format json` output (one object per line) by service."""
    rows: dict[str, _PsRow] = {}
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        record = json.loads(line)
        row = _PsRow(
            service=str(record.get("Service", "")),
            state=str(record.get("State", "")),
            health=str(record.get("Health", "") or ""),
            exit_code=int(record.get("ExitCode", 0) or 0),
            container_id=str(record.get("ID", "")),
            name=str(record.get("Name", "")),
        )
        rows[row.service] = row
    return rows


@dataclass(frozen=True)
class DockerProvider:
    """Runs compose-defined environments on the local Docker daemon via the `docker` CLI.

    Attributes:
        policy: What specs may be granted; the default grants no egress at all.
        proxy_placement: How the run's proxy is reached from a service: `in_container` (the
            exec-tunneled listener, which needs no network route and leaves no path from
            containers to the driver) or `host_gateway` (a host-listening socket at
            `host.docker.internal`, which every `x-egress` service can reach, along with
            everything else listening on the host; kept for debugging).
        listener_port: The in-container listener's port; sidecars refuse it from other
            containers.
        start_timeout_s: One deadline for `docker compose up -d` plus the readiness poll.
        build_timeout_s: Budget for one `docker build`.
        pull_timeout_s: Budget for one `docker pull`.
        connection: The daemon to use, or None for the process default (shared by every
            provider that names none). Providers aimed at the same daemon should share one: it
            carries the toolchain check, the build-policy canary and the build locks.
        egress_relay: Where the sidecars of services with an allowlist send what they let
            through (`egress.EgressRelay`), for a daemon on a machine that has no route of its
            own and is held to an allowlist by a relay outside it. None, the default, lets
            each sidecar connect out directly. With a relay, a service with unrestricted
            egress can't start, and the `host_gateway` placement is refused.
    """

    policy: ProviderPolicy = ProviderPolicy()
    proxy_placement: ProxyPlacementMode = "in_container"
    listener_port: int = 8971
    start_timeout_s: float = 300.0
    build_timeout_s: float = 1800.0
    pull_timeout_s: float = 600.0
    connection: DockerConnection | None = None
    egress_relay: EgressRelay | None = None

    @property
    def _conn(self) -> DockerConnection:
        return self.connection if self.connection is not None else default_connection()

    async def build(self, spec: EnvironmentSpec) -> None:
        """Make every image the spec runs present: pull a pinned `image:`, build a `build:`
        service, build an `x-layer` on top of its built or pinned base, and pull the sidecar
        image. Only what is needed to produce an absent image is fetched: a present layered
        image needs neither its base nor a builder. Every build runs under the source policy.
        Admission runs first, so a spec the policy refuses builds nothing."""
        await _ensure_requirements(self._conn)
        admitted = admit(spec, self.policy)
        platform = await _platform(self._conn)
        images = service_images(spec, platform)
        for name, service in spec.compose.services.items():
            final = images[name]
            if await _images_present(self._conn, [final]):
                continue
            if service.build is not None:
                base = image_tag(spec, service.build, platform)
                if not await _images_present(self._conn, [base]):
                    async with self._conn.build_lock(base):
                        if not await _images_present(self._conn, [base]):
                            await self._build_image(spec, service.build, base)
            else:
                assert service.image is not None
                base = service.image
                await self._ensure_pulled(base)
            if service.layer is not None:
                async with self._conn.build_lock(final):
                    if not await _images_present(self._conn, [final]):
                        await self._build_layer(spec, service, base, final)
        for reference in sorted(sidecar_images(admitted)):
            await self._ensure_pulled(reference)

    async def _ensure_pulled(self, reference: str) -> None:
        if await _images_present(self._conn, [reference]):
            return
        exit_code, _, stderr = await self._conn.run(
            ["pull", reference], timeout_s=self.pull_timeout_s
        )
        if exit_code != 0:
            raise ContainerError(
                f"docker pull {reference} failed: {stderr.strip()[-_MAX_LOG_CHARS:]}",
                kind=AgentRunFailureKind.IMAGE_BUILD_FAILED,
            )

    async def _build_image(self, spec: EnvironmentSpec, build: BuildDefinition, tag: str) -> None:
        with tempfile.TemporaryDirectory(prefix="compose-build-") as tmp:
            root = Path(tmp)
            tree = root / "tree"
            _write_tree(spec.files, tree)
            args = ["--file", str(tree / build.dockerfile), "--tag", tag]
            for key in sorted(build.args):
                args += ["--build-arg", f"{key}={build.args[key]}"]
            if build.target is not None:
                args += ["--target", build.target]
            args.append(str(tree / build.context))
            await self._run_build(args, root, what=build.dockerfile, local_images=())

    async def _build_layer(
        self, spec: EnvironmentSpec, service: ServiceDefinition, base: str, tag: str
    ) -> None:
        """Apply the service's `x-layer` on top of `base` as root, restoring the base's user."""
        assert service.layer is not None
        raw_config = await self._conn.check(
            ["image", "inspect", "--format", "{{json .Config}}", base], timeout_s=60.0
        )
        config = cast(dict[str, object], json.loads(raw_config))
        triggers = config.get("OnBuild")
        if isinstance(triggers, list) and triggers:
            count = len(cast(list[object], triggers))
            raise EnvironmentSpecError(
                f"services.{service.name}: the image carries {count} ONBUILD trigger(s), "
                "which a layer build on top of it would run; x-layer needs a base without them"
            )
        user = config.get("User")
        with tempfile.TemporaryDirectory(prefix="compose-layer-") as tmp:
            root = Path(tmp)
            context = root / "context"
            context.mkdir()
            _write_tree(spec.context_files(service.layer), context)
            dockerfile = root / "Dockerfile"
            dockerfile.write_text(
                layer_dockerfile(
                    base,
                    spec.dockerfile_text(service.layer),
                    user if isinstance(user, str) else None,
                )
            )
            await self._run_build(
                ["--file", str(dockerfile), "--tag", tag, str(context)],
                root,
                what=f"{service.layer.dockerfile} (layer on {base})",
                # A built base is a local tag, which the policy must name; a pinned base is
                # covered by the digest rule.
                local_images=[base] if service.build is not None else [],
            )

    async def _run_build(
        self, args: list[str], root: Path, *, what: str, local_images: Sequence[str]
    ) -> None:
        """`docker build` under the source policy and pinned frontend; a policy denial is the
        spec's fault (`EnvironmentSpecError`), anything else the build's."""
        await _ensure_policy_enforced(self._conn)
        policy_path = root / "source-policy.json"
        policy_path.write_text(json.dumps(source_policy(local_images=local_images)))
        try:
            exit_code, _, stderr = await self._conn.run(
                ["build", *frontend_build_args(), *args],
                timeout_s=self.build_timeout_s,
                extra_env={POLICY_ENV_VAR: str(policy_path)},
            )
        except TimeoutError as exc:
            raise ContainerError(
                f"docker build of {what} exceeded {self.build_timeout_s}s",
                kind=AgentRunFailureKind.IMAGE_BUILD_FAILED,
            ) from exc
        if exit_code == 0:
            return
        denied = denied_source(stderr)
        if denied is not None:
            raise EnvironmentSpecError(
                f"{what}: the build policy denied the source {denied!r} (images must be "
                "digest-pinned, and ADD may not fetch from the network)"
            )
        raise ContainerError(
            f"docker build of {what} failed: {stderr.strip()[-4000:]}",
            kind=AgentRunFailureKind.IMAGE_BUILD_FAILED,
        )

    async def prepare(self, spec: EnvironmentSpec) -> PreparedEnvironment:
        """Make every image the spec runs present (as `build`), then resolve each service's to an
        immutable reference: a pinned `image:` keeps its digest, a built or layered image is
        recorded by its image ID on this daemon."""
        await self.build(spec)
        admitted = admit(spec, self.policy)
        platform = await _platform(self._conn)
        final = service_images(spec, platform)
        images: dict[str, str] = {}
        recipes: dict[str, str] = {}
        for name, reference in final.items():
            service = spec.compose.services[name]
            if service.build is None and service.layer is None:
                images[name] = reference
                continue
            recipes[name] = reference
            images[name] = (
                await self._conn.check(
                    ["image", "inspect", "--format", "{{.Id}}", reference], timeout_s=60.0
                )
            ).strip()
        sidecars = sidecar_images(admitted)
        return PreparedEnvironment(
            spec=spec,
            admitted=admitted,
            platform=platform,
            images=images,
            no_new_privileges=self.policy.no_new_privileges,
            sidecar_image=next(iter(sidecars)) if sidecars else None,
            recipes=recipes,
        )

    @contextlib.asynccontextmanager
    async def environment(
        self,
        prepared: PreparedEnvironment,
        *,
        may_exit: frozenset[str] = frozenset(),
        remote_teardown: bool = True,
    ) -> AsyncIterator["DockerEnvironment"]:
        """`start`, then tear down on the way out, shielded so a cancelled block still cleans up
        (the cancellation propagates once it is done).

        `remote_teardown=False` leaves the project on the daemon, for a caller that disposes of
        the whole daemon host instead; the driver's local workspace is removed either way."""
        environment = await self.start(prepared, may_exit=may_exit, remote_teardown=remote_teardown)
        try:
            yield environment
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    if remote_teardown:
                        await environment.stop()
                finally:
                    environment.discard_local()

    async def start(
        self,
        source: EnvironmentSpec | PreparedEnvironment,
        *,
        may_exit: frozenset[str] = frozenset(),
        remote_teardown: bool = True,
    ) -> "DockerEnvironment":
        """Start a prepared environment exactly as prepared, or prepare a spec and start it.

        A prepared environment is never built or resolved again: every image it names must be on
        the daemon, its platform must be the daemon's, and this provider's policy must give it the
        same grants and execution settings. The workload is rendered from the record; this
        provider contributes only how it is reached (connection, project, proxy placement and
        listener port, timeouts). A failed start tears down what it started (on the daemon only
        under `remote_teardown`) and always removes its local workspace."""
        spec = source.spec if isinstance(source, PreparedEnvironment) else source
        unknown = may_exit - set(spec.compose.services)
        if unknown:
            raise ValueError(f"may_exit names unknown services: {sorted(unknown)}")
        if self.proxy_placement == "host_gateway" and not self._conn.host_gateway_reaches_driver:
            raise UnsupportedCapabilityError(
                f"the host_gateway proxy placement needs a daemon whose containers reach this "
                f"machine at {_HOST_GATEWAY_HOSTNAME}, and {self._conn.target} is not known to be "
                "one; use the in_container placement"
            )
        if self.proxy_placement == "host_gateway" and self.egress_relay is not None:
            raise UnsupportedCapabilityError(
                "the host_gateway proxy placement reaches the driver over the daemon's own "
                "route, which a daemon behind an egress relay doesn't have; use the "
                "in_container placement"
            )
        # Before anything else: an older daemon silently ignores the isolated-gateway option the
        # internal networks below rely on, whether or not the images turn out to be cached.
        await _ensure_requirements(self._conn)
        prepared = source if isinstance(source, PreparedEnvironment) else await self.prepare(source)
        if (
            dict(admit(spec, self.policy)) != dict(prepared.admitted)
            or self.policy.no_new_privileges != prepared.no_new_privileges
        ):
            raise EnvironmentSpecError(
                "the environment was prepared under different grants or execution settings than "
                "this provider's policy gives it; prepare it with this provider"
            )
        admitted = prepared.admitted
        platform = await _platform(self._conn)
        if prepared.platform != platform:
            raise ContainerError(
                f"the environment was prepared for {prepared.platform}, and {self._conn.target} is "
                f"{platform}"
            )
        references = [*prepared.images.values()]
        if prepared.sidecar_image is not None:
            references.append(prepared.sidecar_image)
        if not await _images_present(self._conn, references):
            raise ContainerError(
                f"an image the prepared environment runs is not on {self._conn.target} (pruned, or "
                "prepared elsewhere); prepare it again"
            )
        project = uuid.uuid4().hex[:12]
        project_dir = Path(tempfile.mkdtemp(prefix="compose-env-"))
        # The environment owns everything from here on, so a failed start is cleaned up by the
        # same `stop()` as a finished one. Anything is recorded before the request that creates
        # it: if a reply is lost the resource may exist anyway, and `stop()` tolerates absent ones.
        environment = DockerEnvironment(
            project=project,
            project_dir=project_dir,
            tree_dir=project_dir / "tree",
            generated_file=project_dir / "compose.generated.yaml",
            spec=spec,
            admitted=admitted,
            may_exit=may_exit,
            proxy_placement_mode=self.proxy_placement,
            listener_port=self.listener_port,
            start_timeout_s=self.start_timeout_s,
            connection=self._conn,
        )
        try:
            _write_tree(spec.files, environment.tree_dir)
            cidrs: dict[str, str] = {}
            for network in spec.compose.networks:
                name = external_network_name(project, network)
                environment._networks.append(name)  # pyright: ignore[reportPrivateUsage]
                await self._conn.check(
                    [
                        "network",
                        "create",
                        "--internal",
                        "-o",
                        "com.docker.network.bridge.gateway_mode_ipv4=isolated",
                        name,
                    ],
                    timeout_s=60.0,
                )
                cidrs[network] = await _network_ipv4_cidr(self._conn, name)
            document = render_overlay(
                spec,
                OverlayOptions(
                    project=project,
                    admitted=admitted,
                    internal_cidrs=cidrs,
                    images=prepared.images,
                    **(
                        {"sidecar_image": prepared.sidecar_image}
                        if prepared.sidecar_image is not None
                        else {}
                    ),
                    sidecar_cpus=_SIDECAR_CPUS,
                    sidecar_memory_mb=_SIDECAR_MEMORY_MB,
                    host_gateway=(
                        _HOST_GATEWAY_HOSTNAME if self.proxy_placement == "host_gateway" else None
                    ),
                    listener_port=self.listener_port,
                    no_new_privileges=prepared.no_new_privileges,
                    relay=self.egress_relay,
                ),
            )
            environment.generated_file.write_text(
                yaml.safe_dump(document, sort_keys=False, default_flow_style=False),
                encoding="utf-8",
            )
            await environment._start_all()  # pyright: ignore[reportPrivateUsage]
        except BaseException:
            with anyio.CancelScope(shield=True):
                try:
                    if remote_teardown:
                        await environment.stop()
                except Exception as cleanup_error:  # the start's own failure is what is raised
                    logger.warning(
                        "cleanup after the failed start of project %s left resources behind: %s",
                        project,
                        cleanup_error,
                    )
                finally:
                    environment.discard_local()
            raise
        return environment


@contextlib.contextmanager
def _collect(errors: list[ContainerError], step: str) -> Generator[None]:
    """Run a teardown step, deferring its `ContainerError` or timeout so later steps still run."""
    try:
        yield
    except ContainerError as exc:
        errors.append(exc)
    except TimeoutError as exc:
        error = ContainerError(f"{step} timed out")
        error.__cause__ = exc
        errors.append(error)


async def _wait_for_exit(connection: DockerConnection, container_id: str) -> int | None:
    """The container's exit code once it exits, or None when it is already gone."""
    exit_code, stdout, stderr = await connection.run(["wait", container_id])
    if exit_code != 0:
        if "no such container" in stderr.lower():
            return None
        raise DockerCommandError(["docker", "wait", container_id], exit_code, stderr)
    return int(stdout.strip())


@dataclass
class DockerEnvironment:
    """A running compose project. Obtain via `DockerProvider.start`."""

    project: str
    project_dir: Path
    tree_dir: Path
    generated_file: Path
    spec: EnvironmentSpec
    admitted: Mapping[str, AdmittedService]
    may_exit: frozenset[str]
    proxy_placement_mode: ProxyPlacementMode
    listener_port: int
    start_timeout_s: float
    connection: DockerConnection
    _networks: list[str] = field(default_factory=list[str])
    _containers: dict[str, DockerContainer] = field(default_factory=dict[str, DockerContainer])
    _sidecars: dict[str, DockerContainer] = field(default_factory=dict[str, DockerContainer])
    _image_ids: dict[str, str] = field(default_factory=dict[str, str])
    _pending: list[str] = field(default_factory=list[str])
    _exits: dict[str, ServiceExit] = field(default_factory=dict[str, ServiceExit])
    _stopped_services: set[str] = field(default_factory=set[str])
    _stopping: bool = False
    _stopped: bool = False

    # --- Environment protocol ---------------------------------------------------------------

    @property
    def services(self) -> Mapping[str, Container]:
        return dict(self._containers)

    @property
    def image_ids(self) -> Mapping[str, str]:
        return dict(self._image_ids)

    def proxy_placement(self, name: str) -> ProxyPlacement:
        service = self.spec.compose.services[name]
        if self.proxy_placement_mode == "host_gateway" and service.egress is not None:
            open_port: Callable[[Container, int], Awaitable[None]] | None = None
            if service.egress.kind == "allow":
                # Only the allowlist sidecar relays TCP through gost. An unrestricted uplink
                # reaches the host gateway directly, and its sidecar has no redirect to exempt.
                async def exempt(container: Container, port: int) -> None:
                    await self._exempt_host_gateway_port(name, port)

                open_port = exempt
            return HostGatewayProxyPlacement(
                host_from_container=_HOST_GATEWAY_HOSTNAME, open_port=open_port
            )
        return InContainerProxyPlacement(inner_port=self.listener_port)

    async def _exempt_host_gateway_port(self, name: str, port: int) -> None:
        """Let service `name` reach the host gateway on `port` directly, bypassing its egress
        relay; a no-op for a service without an allowlist sidecar (only that sidecar installs
        the redirect). See `egress.render_direct_host_gateway_rule` for why the capture proxy's
        port must not be relayed."""
        service = self.spec.compose.services[name]
        sidecar = self._sidecars.get(name)
        if sidecar is None or service.egress is None or service.egress.kind != "allow":
            return
        await self.connection.check(
            [
                "exec",
                sidecar.container_id,
                "sh",
                "-c",
                render_direct_host_gateway_rule(_HOST_GATEWAY_HOSTNAME, port),
            ],
            timeout_s=60.0,
        )

    async def start_service(self, name: str) -> None:
        service = self.spec.compose.services[name]
        if not service.profiles:
            raise ContainerError(f"service {name!r} has no profiles; compose started it at `up`")
        if name in self._containers:
            raise ContainerError(f"service {name!r} has already been started")
        order = self._start_order(name, set())
        try:
            with anyio.fail_after(self.start_timeout_s):
                for step in order:
                    # The previous step's readiness wait left nothing pending; from here on the
                    # deadline is about this step (its dependency check and sidecar included).
                    self._pending = self._with_sidecars([step])
                    await self._check_dependencies(step)
                    await self._launch([step], deferred=True)
        except TimeoutError as exc:
            raise self._timed_out() from exc

    async def stop_service(self, name: str) -> None:
        container = self._containers[name]
        self._stopped_services.add(name)
        await self.connection.run(["stop", "--time", "10", container.container_id], timeout_s=120.0)

    async def watch(self, name: str) -> ServiceExit:
        """Wait for the service's container or, where it has one, its egress sidecar to exit,
        whichever comes first (a dead sidecar leaves the service with no way out)."""
        if name in self._exits:
            return self._exits[name]
        waits = {False: self._containers[name].container_id}
        sidecar = self._sidecars.get(name)
        if sidecar is not None:
            waits[True] = sidecar.container_id
        first: list[tuple[bool, int | None]] = []
        failures: list[Exception] = []

        async def wait_one(is_sidecar: bool, container_id: str, scope: anyio.CancelScope) -> None:
            try:
                exit_code = await _wait_for_exit(self.connection, container_id)
            except Exception as exc:  # raised below, outside the task group
                failures.append(exc)
            else:
                if not first:
                    first.append((is_sidecar, exit_code))
            scope.cancel()

        async with anyio.create_task_group() as task_group:
            for is_sidecar, container_id in waits.items():
                task_group.start_soon(wait_one, is_sidecar, container_id, task_group.cancel_scope)
        if failures:
            raise failures[0]
        is_sidecar, exit_code = first[0]
        exit = ServiceExit(
            service=name,
            exit_code=exit_code,
            expected=self._stopping or name in self._stopped_services,
            egress_sidecar=is_sidecar,
        )
        self._exits.setdefault(name, exit)
        return self._exits[name]

    def service_exit(self, name: str) -> ServiceExit | None:
        if name not in self.spec.compose.services:
            raise KeyError(name)
        return self._exits.get(name)

    async def stop(self) -> None:
        """Tear the project down. Every step runs even when an earlier one fails; the failures
        are raised together at the end, and the environment stays stoppable so a caller can retry
        (a retry repeats every step, each of which tolerates an already-removed resource). Also
        cleans up after a start that failed partway."""
        self._stopping = True
        if self._stopped:
            return
        errors: list[ContainerError] = []
        if self.generated_file.exists():
            with _collect(errors, "docker compose down"):
                exit_code, _, stderr = await self.connection.run(
                    self._compose_args(
                        "--profile", "*", "down", "--remove-orphans", "--volumes", "--timeout", "5"
                    ),
                    timeout_s=_DOWN_TIMEOUT_S,
                )
                if exit_code != 0:
                    raise ContainerError(
                        f"docker compose down failed: {stderr.strip()[-_MAX_LOG_CHARS:]}"
                    )
        # Whatever `down` left behind, or skipped because it failed: containers first (they
        # hold the networks and volumes), then compose's own networks and volumes.
        for kind, remove in (
            ("container", ["rm", "--force"]),
            ("network", ["network", "rm"]),
            ("volume", ["volume", "rm", "--force"]),
        ):
            listed: list[str] = []
            with _collect(errors, f"listing leftover {kind}s"):
                listed = await self._labeled(kind)
            for resource in listed:
                with _collect(errors, f"removing {kind} {resource}"):
                    exit_code, _, stderr = await self.connection.run(
                        [*remove, resource], timeout_s=60.0
                    )
                    if exit_code != 0 and "no such" not in stderr.lower():
                        raise DockerCommandError(["docker", *remove, resource], exit_code, stderr)
        for network in self._networks:
            with _collect(errors, f"removing network {network}"):
                await _remove_network(self.connection, network)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ContainerError(
                f"teardown of project {self.project} failed at {len(errors)} steps: "
                + "; ".join(str(error) for error in errors)
            ) from errors[0]
        self.discard_local()
        self._stopped = True

    def discard_local(self) -> None:
        """Remove the driver's local workspace (the spec's files and the generated compose file).
        After this, `stop()` can no longer run `compose down`, but still removes the project's
        labeled containers, networks and volumes."""
        shutil.rmtree(self.project_dir, ignore_errors=True)

    async def _labeled(self, kind: str) -> list[str]:
        """Ids of the project's containers, or names of its compose-created networks/volumes."""
        command = {
            "container": ["ps", "-aq"],
            "network": ["network", "ls", "-q"],
            "volume": ["volume", "ls", "-q"],
        }[kind]
        listed = await self.connection.check(
            [*command, "--filter", f"label={_PROJECT_LABEL}={self.project}"], timeout_s=60.0
        )
        return listed.split()

    # --- internals ------------------------------------------------------------------------------

    def _compose_args(self, *args: str) -> list[str]:
        return compose_args(
            "--project-directory",
            str(self.tree_dir),
            "-p",
            self.project,
            "-f",
            str(self.generated_file),
            *args,
        )

    async def _compose(self, *args: str) -> str:
        exit_code, stdout, stderr = await self.connection.run(self._compose_args(*args))
        if exit_code != 0:
            raise ContainerError(
                f"docker compose {' '.join(args[:3])} failed: {stderr.strip()[-_MAX_LOG_CHARS:]}"
            )
        return stdout

    async def _ps(self) -> dict[str, _PsRow]:
        return _parse_ps(await self._compose("ps", "-a", "--format", "json"))

    def _with_sidecars(self, names: Iterable[str]) -> list[str]:
        result: list[str] = []
        for name in names:
            result.append(name)
            if self.admitted[name].egress is not None:
                result.append(sidecar_name(name))
        return result

    async def _start_all(self) -> None:
        startup = list(self.spec.compose.startup_services())
        try:
            with anyio.fail_after(self.start_timeout_s):
                await self._launch(startup, deferred=False)
        except TimeoutError as exc:
            raise self._timed_out() from exc

    async def _launch(self, services: Sequence[str], *, deferred: bool) -> None:
        """Create `services` and wait for them under the one readiness rule, whichever path
        called: a service's egress sidecar is created first and must be healthy before the
        service joins its namespace; then every listed service must be running (healthy where it
        declares a healthcheck; a `may_exit` service may instead have exited 0). A deferred
        (profiled) service is started alone with `--no-deps`, so compose does not re-run
        dependencies that already completed; the initial `up` lets compose order the author's
        dependencies among the services it starts."""
        profile = ("--profile", "*") if deferred else ()
        sidecars = [sidecar_name(s) for s in services if self.admitted[s].egress is not None]
        # What the deadline is about, at each point: the services and their sidecars while the
        # sidecars are created and awaited, then the services alone (their `up -d` blocks on
        # `depends_on` conditions and can run into the deadline itself). `_await_ready` narrows
        # the list as things become ready and leaves it empty when they all have.
        self._pending = self._with_sidecars(services)
        if sidecars:
            await self._compose(*profile, "up", "-d", "--no-build", "--no-deps", *sidecars)
            await self._await_ready(sidecars)
        no_deps = ("--no-deps",) if deferred else ()
        self._pending = list(services)
        try:
            await self._compose(*profile, "up", "-d", "--no-build", *no_deps, *services)
        except ContainerError:
            # `up` itself failed, typically because a dependency exited before its dependents
            # could start; attribute that to the service that died.
            await self._fail_on_exited()
            raise
        await self._await_ready(list(services))

    def _timed_out(self) -> ServiceStartError:
        """The start deadline passed: name the services still not ready (one, if it is one)."""
        authors = sorted({self._author_of(service)[0] for service in self._pending})
        return ServiceStartError(
            authors[0] if len(authors) == 1 else None,
            f"the environment did not become ready within {self.start_timeout_s}s; still waiting "
            f"on {', '.join(repr(author) for author in authors)}",
        )

    async def _fail_on_exited(self) -> None:
        """Raise a `ServiceStartError` for the first container that has exited, logs included."""
        rows = await self._ps()
        for row in rows.values():
            if row.state in ("exited", "dead"):
                author, is_sidecar = self._author_of(row.service)
                if not is_sidecar and author in self.may_exit and row.exit_code == 0:
                    continue  # a job that completed, as it may
                await self._fail(row, author, is_sidecar, f"exited with code {row.exit_code}")

    def _start_order(self, name: str, seen: set[str]) -> list[str]:
        """Dependency-ordered list of never-run services to start for `name`, `name` last."""
        if name in seen:
            return []
        seen.add(name)
        order: list[str] = []
        for dependency in self.spec.compose.services[name].depends_on:
            if dependency not in self._containers:
                order.extend(self._start_order(dependency, seen))
        order.append(name)
        return order

    async def _check_dependencies(self, name: str) -> None:
        """Every already-run dependency of `name` must satisfy its condition right now."""
        conditions = self.spec.compose.services[name].depends_on
        if not conditions:
            return
        rows = await self._ps()
        for dependency, condition in conditions.items():
            row = rows.get(dependency)
            if row is None:
                raise ServiceStartError(dependency, f"has not been started (needed by {name!r})")
            completed = row.state == "exited" and row.exit_code == 0
            satisfied = {
                "service_started": row.state == "running" or completed,
                "service_healthy": row.state == "running" and row.health == "healthy",
                "service_completed_successfully": completed,
            }.get(condition, False)
            if not satisfied:
                raise ServiceStartError(
                    dependency,
                    f"does not satisfy {condition!r} (state {row.state!r}, health "
                    f"{row.health or 'none'!r}, exit code {row.exit_code}) needed by {name!r}",
                )

    def _author_of(self, service: str) -> tuple[str, bool]:
        """(author service name, whether `service` is that service's egress sidecar)."""
        if service in self.spec.compose.services:
            return service, False
        for name in self.spec.compose.services:
            if sidecar_name(name) == service:
                return name, True
        return service, False

    async def _await_ready(self, services: Sequence[str]) -> None:
        """Poll `compose ps -a` until every listed service is ready, or fail the start."""
        pending = list(services)
        while True:
            rows = await self._ps()
            still: list[str] = []
            for service in pending:
                row = rows.get(service)
                if row is None:
                    still.append(service)
                    continue
                author, is_sidecar = self._author_of(service)
                may_exit = not is_sidecar and author in self.may_exit
                needs_health = is_sidecar or self.spec.compose.services[author].has_healthcheck
                if row.state == "running":
                    if row.health == "unhealthy":
                        await self._fail(row, author, is_sidecar, "became unhealthy")
                    if needs_health and row.health != "healthy":
                        still.append(service)
                        continue
                elif row.state == "exited":
                    if not (may_exit and row.exit_code == 0):
                        await self._fail(
                            row, author, is_sidecar, f"exited with code {row.exit_code}"
                        )
                elif row.state in ("dead", "removing", "paused"):
                    await self._fail(row, author, is_sidecar, f"is {row.state}")
                else:
                    still.append(service)
                    continue
                handle = DockerContainer(
                    container_id=row.container_id, name=row.name, connection=self.connection
                )
                if is_sidecar:
                    self._sidecars.setdefault(author, handle)
                else:
                    self._containers.setdefault(service, handle)
                    if service not in self._image_ids:
                        image = await self.connection.check(
                            ["inspect", "--format", "{{.Image}}", row.container_id], timeout_s=60.0
                        )
                        self._image_ids[service] = image.strip()
            pending = still
            self._pending = pending
            if not pending:
                return
            await anyio.sleep(_READINESS_POLL_INTERVAL_S)

    async def _fail(self, row: _PsRow, author: str, is_sidecar: bool, what: str) -> None:
        logs = ""
        with contextlib.suppress(Exception):
            _, stdout, stderr = await self.connection.run(
                ["logs", "--tail", str(_LOG_TAIL_LINES), row.container_id], timeout_s=60.0
            )
            logs = (stdout + stderr).strip()[-_MAX_LOG_CHARS:]
        subject = f"egress sidecar of {author!r}" if is_sidecar else f"{author!r}"
        message = f"{subject} {what} during startup"
        if logs:
            message += f"; logs:\n{logs}"
        raise ServiceStartError(author, message)
