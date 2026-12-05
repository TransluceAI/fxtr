"""Running the `docker` CLI (compose included) with a controlled environment.

Everything the container layer asks Docker to do goes through a `DockerConnection`, so that
nothing from the driver's own environment can reach a container by accident:

* The subprocess environment holds only what the CLI needs (`PATH`, `HOME`, and the variables
  that select the connection's daemon). Compose would otherwise resolve `${VAR}` references and
  `environment: [NAME]` entries against the driver's environment.
* `DOCKER_CONFIG` points at a directory this module owns. For the process's own daemon it holds
  the user's client configuration minus its `proxies` section: Docker injects `proxies`
  (credentials included) into every container's environment and every build's arguments,
  invisibly to compose's output. Registry credentials and the current context are kept.
* A connection to any other daemon can use only registry credentials passed to it explicitly,
  since the daemon on the far end is not trusted with the user's. An empty configuration would
  not achieve that: with no credential settings at all, the CLI goes looking for the platform's
  credential helper (`docker-credential-osxkeychain`, `-desktop`, ...) on `PATH` and sends what
  it finds with every pull. So the configuration names a credential store of our own,
  `behaviors-none`, which never has any credentials, and its helper comes first on `PATH`.
* The `contexts` and `cli-plugins` directories are linked into every owned configuration, and
  the user's `cliPluginsExtraDirs` setting (where Homebrew installs plugins) is copied into it,
  so contexts, Docker Desktop and the compose/buildx plugins keep working.
* Every compose invocation passes `--env-file /dev/null`: a `.env` next to a compose file
  configures compose itself (`COMPOSE_PROFILES` activates dormant services) regardless of the
  process environment.
"""

import atexit
import contextlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

import anyio
import anyio.abc

from behaviors.rollouts.agents.containers.build_policy import POLICY_ENV_VAR
from behaviors.rollouts.agents.containers.errors import (
    ContainerError,
    DockerConnectionLost,
    ExecTimeoutError,
)
from behaviors.rollouts.agents.containers.exec_stream import ExecStream
from behaviors.rollouts.agents.containers.socket_tunnel import SocketTunnel, TunnelGeneration

_BASE_VARIABLES = ("PATH", "HOME", "SSL_CERT_FILE", "SSL_CERT_DIR", "TMPDIR")
# How the process environment selects its own daemon; passed only to the process default.
_PROCESS_DAEMON_VARIABLES = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "DOCKER_API_VERSION",
)
# Contexts that point at the platform's own local daemon, whose host gateway is this machine.
_LOCAL_CONTEXTS = ("default", "desktop-linux")
# What a single command may add to its connection's environment.
_COMMAND_SETTINGS = frozenset({POLICY_ENV_VAR})
# A command that failed because its tunnel died usually exits a moment before the tunnel's own
# exit is observed; this is how long a failure waits to find out whether that was the cause.
_LOSS_GRACE_S = 0.5

CredentialPolicy = Literal["user", "explicit_only"]
"""`user`: the user's registry credentials and helpers (the process's own daemon only).
`explicit_only`: none, apart from credentials a command is given explicitly."""
_config_dirs: dict[CredentialPolicy, Path] = {}
_NULL_STORE = "behaviors-none"
# A credential helper that has nothing and stores nothing. "credentials not found in native
# keychain" is the reply the CLI treats as "no credentials for this registry".
_NULL_HELPER = """#!/bin/sh
cat >/dev/null
case "$1" in
  list) echo '{}' ;;
  get) echo 'credentials not found in native keychain'; exit 1 ;;
  *) echo 'this credential store holds nothing'; exit 1 ;;
esac
"""
_null_helper_dir: Path | None = None
# How much of a long-lived process's stderr is kept once its stream is closed.
_STDERR_TAIL_BYTES = 8192
# Client settings that say where the CLI finds its plugins. They hold no credentials, so a
# configuration without the user's credentials keeps them.
_PLUGIN_CONFIG_KEYS = ("cliPluginsExtraDirs",)
# Answers for one registry only, from a file next to it; nothing else. Used for a command given
# credentials explicitly (`RegistryAuth`).
_EXPLICIT_STORE = "behaviors-explicit"
_EXPLICIT_HELPER = """#!/bin/sh
case "$1" in
  get)
    read -r server
    server=${server#https://}
    server=${server%/}
    if [ "$server" = "$(cat "$(dirname "$0")/registry")" ]; then
      cat "$(dirname "$0")/credentials.json"
    else
      echo 'credentials not found in native keychain'; exit 1
    fi ;;
  list) cat >/dev/null; echo '{}' ;;
  *) cat >/dev/null; echo 'this credential store is read-only'; exit 1 ;;
esac
"""


@dataclass(frozen=True)
class RegistryAuth:
    """Credentials for one registry, given to one command explicitly (a push, say).

    Attributes:
        registry: The registry host, e.g. `111122223333.dkr.ecr.us-west-2.amazonaws.com`.
        username: For ECR, `AWS`.
        password: The token. Never part of `repr`.
    """

    registry: str
    username: str
    password: str = field(repr=False)


@contextlib.contextmanager
def _explicit_credentials(base: Mapping[str, str], auth: RegistryAuth) -> Iterator[dict[str, str]]:
    """An environment whose CLI configuration holds `auth` and nothing else, for one command:
    the credential store answers only for `auth.registry` (every other registry, and a remote
    daemon pulling elsewhere, gets nothing), and is removed when the command ends."""
    directory = Path(tempfile.mkdtemp(prefix="docker-auth-"))
    try:
        os.chmod(directory, 0o700)
        (directory / "registry").write_text(auth.registry, encoding="utf-8")
        secret = directory / "credentials.json"
        secret.touch(mode=0o600)
        secret.write_text(
            json.dumps({"Username": auth.username, "Secret": auth.password}), encoding="utf-8"
        )
        helper = directory / f"docker-credential-{_EXPLICIT_STORE}"
        helper.write_text(_EXPLICIT_HELPER, encoding="utf-8")
        helper.chmod(0o700)
        config_dir = directory / "config"
        config_dir.mkdir(mode=0o700)
        (config_dir / "config.json").write_text(
            json.dumps(
                {"credsStore": _NULL_STORE, "credHelpers": {auth.registry: _EXPLICIT_STORE}}
            ),
            encoding="utf-8",
        )
        configured = base.get("DOCKER_CONFIG")
        source = Path(configured) if configured else _user_config_dir()
        for linked in ("cli-plugins", "contexts"):
            if (source / linked).exists():
                os.symlink((source / linked).resolve(), config_dir / linked)
        env = dict(base)
        env["DOCKER_CONFIG"] = str(config_dir)
        helpers = f"{directory}{os.pathsep}{_null_credential_helper_dir()}"
        env["PATH"] = f"{helpers}{os.pathsep}{env['PATH']}" if env.get("PATH") else helpers
        yield env
    finally:
        shutil.rmtree(directory, ignore_errors=True)


class DockerCommandError(ContainerError):
    """A `docker` CLI invocation failed."""

    def __init__(self, command: Sequence[str], exit_code: int, stderr: str) -> None:
        super().__init__(
            f"`{' '.join(command)}` failed with exit code {exit_code}: {stderr.strip()}"
        )
        self.command = tuple(command)
        self.command_exit_code = exit_code
        self.stderr = stderr


class DockerTimeoutError(ExecTimeoutError, TimeoutError):
    """A `docker` CLI invocation did not finish within its time budget.

    Also a `TimeoutError`, which is what callers that set their own deadline around a command
    catch.
    """


def _user_config_dir() -> Path:
    configured = os.environ.get("DOCKER_CONFIG")
    if configured:
        return Path(configured)
    return Path.home() / ".docker"


def _user_config() -> dict[str, object]:
    source_config = _user_config_dir() / "config.json"
    if not source_config.is_file():
        return {}
    try:
        loaded: object = json.loads(source_config.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {str(key): value for key, value in cast(dict[object, object], loaded).items()}


def _null_credential_helper_dir() -> Path:
    """A module-owned directory holding only the `behaviors-none` credential helper."""
    global _null_helper_dir
    if _null_helper_dir is None:
        directory = Path(tempfile.mkdtemp(prefix="docker-credential-"))
        atexit.register(shutil.rmtree, directory, True)
        helper = directory / f"docker-credential-{_NULL_STORE}"
        helper.write_text(_NULL_HELPER, encoding="utf-8")
        helper.chmod(0o755)
        _null_helper_dir = directory
    return _null_helper_dir


def docker_config_dir(credentials: CredentialPolicy = "user") -> Path:
    """A module-owned `DOCKER_CONFIG` directory for `credentials`, created on first use."""
    existing = _config_dirs.get(credentials)
    if existing is not None:
        return existing
    directory = Path(tempfile.mkdtemp(prefix="docker-config-"))
    atexit.register(shutil.rmtree, directory, True)
    source = _user_config_dir()
    user_config = _user_config()
    if credentials == "user":
        config = user_config
        config.pop("proxies", None)
    else:
        config = {key: user_config[key] for key in _PLUGIN_CONFIG_KEYS if key in user_config}
        config["credsStore"] = _NULL_STORE
    (directory / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    # The CLI discovers `docker compose` and `docker buildx` under `$DOCKER_CONFIG/cli-plugins`
    # (Docker Desktop installs them there), and reads context endpoints from `contexts/`. The
    # contexts link is made even when the user has no contexts yet, so ones created later resolve.
    if (source / "cli-plugins").is_dir():
        os.symlink(source / "cli-plugins", directory / "cli-plugins", target_is_directory=True)
    os.symlink(source / "contexts", directory / "contexts", target_is_directory=True)
    _config_dirs[credentials] = directory
    return directory


def base_environment(credentials: CredentialPolicy) -> dict[str, str]:
    """The environment every connection with `credentials` starts from, before selecting a
    daemon."""
    env = {name: os.environ[name] for name in _BASE_VARIABLES if name in os.environ}
    env["DOCKER_CONFIG"] = str(docker_config_dir(credentials))
    env["DOCKER_BUILDKIT"] = "1"
    if credentials == "explicit_only":
        helpers = str(_null_credential_helper_dir())
        env["PATH"] = f"{helpers}{os.pathsep}{env['PATH']}" if "PATH" in env else helpers
    return env


def docker_environment() -> dict[str, str]:
    """The environment every `docker` subprocess for the process's own daemon runs with.

    The daemon is selected here, once, and only by the environment: when neither `DOCKER_HOST`
    nor `DOCKER_CONTEXT` is set, the user's current context is resolved now and pinned as
    `DOCKER_CONTEXT`. Otherwise it would come from the CLI configuration in effect for each
    command, and a command given its own configuration (explicit registry credentials) would
    silently reach the default daemon instead."""
    env = base_environment("user")
    env.update({name: os.environ[name] for name in _PROCESS_DAEMON_VARIABLES if name in os.environ})
    if "DOCKER_HOST" not in env and "DOCKER_CONTEXT" not in env:
        current = _user_config().get("currentContext")
        if isinstance(current, str) and current:
            env["DOCKER_CONTEXT"] = current
    return env


def process_default_reaches_host_gateway() -> bool:
    """Whether the process's own daemon is the platform's local one, whose containers reach this
    machine at the host gateway. Anything selected by `DOCKER_HOST`, `DOCKER_CONTEXT` or a
    non-local current context may be elsewhere, so it counts as unknown (no)."""
    if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
        return False
    current = _user_config().get("currentContext")
    return current is None or current in _LOCAL_CONTEXTS


def compose_args(*args: str, env_file: str = "/dev/null") -> list[str]:
    """`docker compose` arguments with the controlled `--env-file` in front."""
    return ["compose", "--env-file", env_file, *args]


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def run_docker_sync(
    args: Sequence[str], *, cwd: Path | None = None, timeout_s: float | None = None
) -> tuple[int, str, str]:
    """Run a docker CLI command synchronously against the process's own daemon; returns
    (exit_code, stdout, stderr).

    For the few places that cannot await (spec validation at construction time, which only
    needs the client).
    """
    try:
        result = subprocess.run(
            ["docker", *args],
            cwd=cwd,
            env=docker_environment(),
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ContainerError("the `docker` CLI is not installed or not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise ContainerError(f"`docker {' '.join(args)}` did not finish in {timeout_s}s") from exc
    return result.returncode, _decode(result.stdout), _decode(result.stderr)


@dataclass(frozen=True)
class DockerTls:
    """TLS settings for a `tcp://` daemon.

    Attributes:
        cert_path: Directory holding `ca.pem`, `cert.pem` and `key.pem`.
        verify: Verify the daemon's certificate against `ca.pem`.
    """

    cert_path: Path
    verify: bool = True


@dataclass(frozen=True)
class ProcessDaemon:
    """The daemon the process environment selects (`DOCKER_HOST`, `DOCKER_CONTEXT`, the current
    context), with the user's own client configuration."""

    def describe(self) -> str:
        return "the local Docker daemon"


@dataclass(frozen=True)
class NamedContext:
    """A daemon selected by a named Docker context (`docker context ls`)."""

    name: str

    def describe(self) -> str:
        return f"Docker context {self.name!r}"


@dataclass(frozen=True)
class HostUrl:
    """A daemon at a `DOCKER_HOST` URL (`unix://`, `tcp://`, `ssh://`)."""

    url: str
    tls: DockerTls | None = None

    def describe(self) -> str:
        return self.url


@dataclass(frozen=True)
class ForwardedSocket:
    """A daemon reached through a forwarded local socket (`remote.py`), whose generations every
    command runs on."""

    tunnel: SocketTunnel

    def describe(self) -> str:
        return self.tunnel.target


DockerEndpoint = ProcessDaemon | NamedContext | HostUrl | ForwardedSocket


def _endpoint_environment(endpoint: DockerEndpoint) -> dict[str, str]:
    """The environment every command on `endpoint` starts from. Only the process's own daemon
    gets the user's credentials; this is the one place that decides it."""
    match endpoint:
        case ProcessDaemon():
            return docker_environment()
        case NamedContext(name=name):
            env = base_environment("explicit_only")
            env["DOCKER_CONTEXT"] = name
            if "SSH_AUTH_SOCK" in os.environ:  # an ssh:// context may authenticate with the agent
                env["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
            return env
        case HostUrl(url=url, tls=tls):
            env = base_environment("explicit_only")
            env["DOCKER_HOST"] = url
            if url.startswith("ssh://") and "SSH_AUTH_SOCK" in os.environ:
                env["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
            if tls is not None:
                env["DOCKER_CERT_PATH"] = str(tls.cert_path)
                env["DOCKER_TLS_VERIFY" if tls.verify else "DOCKER_TLS"] = "1"
            return env
        case ForwardedSocket():
            return base_environment("explicit_only")  # DOCKER_HOST is added per generation


class DockerProcess(ExecStream):
    """A long-lived `docker` CLI process (e.g. `docker exec -i`) as a bidirectional byte stream.

    stdout is the receive side; stderr goes to a temp file (`stderr_path`) so it can't deadlock
    the pipe. Closing the stream removes the file and keeps its last `_STDERR_TAIL_BYTES`, which
    `stderr_tail` returns before and after. When the process belongs to a tunnel generation
    that is lost, it is killed, and a read or write that fails because of that raises the
    generation's `DockerConnectionLost` instead of ending the stream.
    """

    def __init__(
        self,
        process: anyio.abc.Process,
        stderr_path: Path,
        generation: TunnelGeneration | None = None,
    ) -> None:
        self._process = process
        self.stderr_path = stderr_path
        self._generation = generation
        self._stderr_tail: str | None = None
        self._closed = False
        self._unregister = generation.on_lost(self._kill) if generation is not None else None

    def stderr_tail(self) -> str:
        """The end of what the process has written to stderr so far (all of it, when short)."""
        if self._stderr_tail is not None:
            return self._stderr_tail
        try:
            with self.stderr_path.open("rb") as stderr_file:
                size = stderr_file.seek(0, os.SEEK_END)
                stderr_file.seek(max(0, size - _STDERR_TAIL_BYTES))
                return _decode(stderr_file.read())
        except OSError:
            return ""

    def _kill(self) -> None:
        if self._process.returncode is None:
            try:
                self._process.kill()
            except ProcessLookupError:
                pass

    async def _lost(self) -> DockerConnectionLost | None:
        generation = self._generation
        if generation is not None and await generation.wait_lost(_LOSS_GRACE_S):
            return generation.lost
        return None

    async def receive(self, max_bytes: int = 65536) -> bytes:
        assert self._process.stdout is not None
        try:
            return await self._process.stdout.receive(max_bytes)
        except (anyio.EndOfStream, anyio.BrokenResourceError) as exc:
            lost = await self._lost()
            if lost is not None:
                raise lost from exc
            raise

    async def send(self, item: bytes) -> None:
        assert self._process.stdin is not None
        try:
            await self._process.stdin.send(item)
        except anyio.BrokenResourceError as exc:
            lost = await self._lost()
            if lost is not None:
                raise lost from exc
            raise

    async def send_eof(self) -> None:
        assert self._process.stdin is not None
        await self._process.stdin.aclose()

    async def client_exit_code(self, timeout_s: float) -> int | None:
        with anyio.move_on_after(timeout_s):
            await self._process.wait()
        code = self._process.returncode
        return code if code is not None and code >= 0 else None

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._unregister is not None:
            self._unregister()
        self._kill()
        try:
            with anyio.CancelScope(shield=True):
                await self._process.aclose()
        finally:
            # One stream is opened per exec (per TCP connection, for the dialer tunnel), so the
            # file must not outlive it.
            self._stderr_tail = self.stderr_tail()
            self.stderr_path.unlink(missing_ok=True)


class DockerConnection:
    """One Docker daemon as this process reaches it.

    Holds what the process has learned about that daemon and may keep for its lifetime: the
    toolchain check, the server platform, the build-policy canary, the per-tag build locks.
    Providers aimed at the same daemon share one; nothing lives in module globals, so two daemons
    in one process never switch a global `DOCKER_HOST` under each other.

    Args:
        endpoint: Which daemon, and how to reach it (default: the process's own). Fixed for the
            connection's lifetime; everything else about how commands run (the environment, the
            credentials they can use) follows from it.
        host_gateway_reaches_driver: Whether a container's host gateway is this machine, so a
            server listening here is reachable at `host.docker.internal`. True only when known.
    """

    def __init__(
        self,
        endpoint: DockerEndpoint | None = None,
        *,
        host_gateway_reaches_driver: bool = False,
    ) -> None:
        self._endpoint: DockerEndpoint = endpoint if endpoint is not None else ProcessDaemon()
        self._env = _endpoint_environment(self._endpoint)
        self._host_gateway_reaches_driver = host_gateway_reaches_driver
        self.requirements_checked = False
        self.policy_enforced = False
        self.platform: str | None = None
        self.build_locks: dict[str, anyio.Lock] = {}

    @property
    def endpoint(self) -> DockerEndpoint:
        return self._endpoint

    @property
    def host_gateway_reaches_driver(self) -> bool:
        return self._host_gateway_reaches_driver

    @classmethod
    def for_context(cls, name: str) -> "DockerConnection":
        return cls(NamedContext(name))

    @classmethod
    def for_host(cls, url: str, *, tls: DockerTls | None = None) -> "DockerConnection":
        return cls(HostUrl(url, tls))

    @property
    def env(self) -> dict[str, str]:
        """The environment every command starts from (a copy). A forwarded-socket connection adds
        the current generation's `DOCKER_HOST` per command."""
        return dict(self._env)

    @property
    def credentials(self) -> CredentialPolicy:
        """Which registry credentials commands on this connection can use."""
        return "user" if isinstance(self.endpoint, ProcessDaemon) else "explicit_only"

    @property
    def target(self) -> str:
        """Describes the daemon, for errors."""
        return self.endpoint.describe()

    @property
    def tunnel(self) -> SocketTunnel | None:
        return self.endpoint.tunnel if isinstance(self.endpoint, ForwardedSocket) else None

    async def _admit(self) -> TunnelGeneration | None:
        return await self.tunnel.admit() if self.tunnel is not None else None

    def _command_env(
        self, generation: TunnelGeneration | None, extra_env: Mapping[str, str] | None
    ) -> dict[str, str]:
        env = dict(self._env)
        if generation is not None:
            env["DOCKER_HOST"] = generation.docker_host
        if extra_env:
            unsupported = set(extra_env) - _COMMAND_SETTINGS
            if unsupported:
                raise ValueError(
                    f"per-command environment may set only {sorted(_COMMAND_SETTINGS)}; "
                    f"{sorted(unsupported)} would override the connection's own settings"
                )
            env.update(extra_env)
        return env

    async def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        extra_env: Mapping[str, str] | None = None,
        registry_auth: RegistryAuth | None = None,
    ) -> tuple[int, str, str]:
        """Run a docker CLI command to completion; returns (exit_code, stdout, stderr).

        `extra_env` adds a per-command setting to the connection's environment; only the
        build's source-policy file is accepted, since anything else could redirect the command or
        change its credentials. `registry_auth` gives this one command credentials for one
        registry and no others (see `RegistryAuth`).
        `timeout_s` covers waiting for the connection as well as the command. Raises
        `DockerTimeoutError` if it elapses (the subprocess is killed by cancellation), and
        `DockerConnectionLost` when the command failed because its tunnel generation was lost or
        the connection can't be re-established.
        """
        try:
            with anyio.fail_after(timeout_s):  # waiting for a reconnection counts too
                generation = await self._admit()
                env = self._command_env(generation, extra_env)
                with contextlib.ExitStack() as stack:
                    if registry_auth is not None:
                        env = stack.enter_context(_explicit_credentials(env, registry_auth))
                    try:
                        result = await anyio.run_process(
                            ["docker", *args], check=False, cwd=cwd, env=env
                        )
                    except FileNotFoundError as exc:
                        raise ContainerError(
                            "the `docker` CLI is not installed or not on PATH"
                        ) from exc
        except TimeoutError as exc:
            raise DockerTimeoutError(
                f"`docker {' '.join(args)}` did not finish in {timeout_s}s"
            ) from exc
        if (
            result.returncode != 0
            and generation is not None
            and await generation.wait_lost(_LOSS_GRACE_S)
        ):
            assert generation.lost is not None
            raise generation.lost
        return result.returncode, _decode(result.stdout), _decode(result.stderr)

    async def check(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        registry_auth: RegistryAuth | None = None,
    ) -> str:
        """Run a docker CLI command and return stdout; raises DockerCommandError on failure."""
        exit_code, stdout, stderr = await self.run(
            args, cwd=cwd, timeout_s=timeout_s, registry_auth=registry_auth
        )
        if exit_code != 0:
            raise DockerCommandError(["docker", *args], exit_code, stderr)
        return stdout

    async def open_process(self, args: Sequence[str]) -> DockerProcess:
        """Start a long-lived docker CLI command with piped stdin and stdout."""
        generation = await self._admit()
        stderr_file = tempfile.NamedTemporaryFile(
            prefix="docker-process-", suffix=".stderr", delete=False
        )
        try:
            process = await anyio.open_process(
                ["docker", *args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                env=self._command_env(generation, None),
            )
        except BaseException as exc:
            stderr_file.close()
            Path(stderr_file.name).unlink(missing_ok=True)
            if isinstance(exc, FileNotFoundError):
                raise ContainerError("the `docker` CLI is not installed or not on PATH") from exc
            raise
        stderr_file.close()
        return DockerProcess(process, Path(stderr_file.name), generation)

    def build_lock(self, tag: str) -> anyio.Lock:
        return self.build_locks.setdefault(tag, anyio.Lock())


async def probe_daemon(env: Mapping[str, str], docker_host: str, *, timeout_s: float = 15.0) -> str:
    """Check that the daemon at `docker_host` answers; returns its ID. Raises `ContainerError`."""
    probe_env = {**env, "DOCKER_HOST": docker_host}
    try:
        with anyio.fail_after(timeout_s):
            result = await anyio.run_process(
                ["docker", "info", "--format", "{{.ID}}"], check=False, env=probe_env
            )
    except TimeoutError as exc:
        raise ContainerError(f"the daemon at {docker_host} did not answer in {timeout_s}s") from exc
    if result.returncode != 0:
        raise ContainerError(_decode(result.stderr).strip() or f"exit {result.returncode}")
    return _decode(result.stdout).strip()


_default_connection: DockerConnection | None = None


def default_connection() -> DockerConnection:
    """The connection to the daemon the process environment selects, shared by every provider
    that is not given one."""
    global _default_connection
    if _default_connection is None:
        _default_connection = DockerConnection(
            host_gateway_reaches_driver=process_default_reaches_host_gateway()
        )
    return _default_connection


async def run_docker(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout_s: float | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    """`DockerConnection.run` on the default connection."""
    return await default_connection().run(args, cwd=cwd, timeout_s=timeout_s, extra_env=extra_env)


async def check_docker(
    args: Sequence[str], *, cwd: Path | None = None, timeout_s: float | None = None
) -> str:
    """`DockerConnection.check` on the default connection."""
    return await default_connection().check(args, cwd=cwd, timeout_s=timeout_s)
