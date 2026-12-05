"""Unit tests for Docker connections that don't need a Docker daemon: per-transport environments,
registry credentials (none from the user for a remote daemon; explicit ones for one command), the
host-gateway capability, the ssh argv, the provider's waits and failed-start cleanup, and tunnel
generations (with stand-in forwarders)."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Sequence
from pathlib import Path

import anyio
import pytest

from behaviors.rollouts.agents.containers import (
    DockerCommandError,
    DockerConnection,
    DockerConnectionLost,
    DockerProvider,
    DockerTls,
    SshTarget,
    TargetMismatchError,
    UnsupportedCapabilityError,
    compose_cli,
    remote,
)
from behaviors.rollouts.agents.containers import docker as docker_module
from behaviors.rollouts.agents.containers.compose_cli import (
    DockerProcess,
    ForwardedSocket,
    HostUrl,
    NamedContext,
)
from behaviors.rollouts.agents.containers.remote import forwarded_socket_connection, ssh_command
from behaviors.rollouts.agents.containers.socket_tunnel import (
    ReconnectPolicy,
    SocketTunnel,
    TunnelGeneration,
)

from .env_specs import compose_spec


@pytest.fixture
def user_docker_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A user Docker config with registry credentials, and fresh owned config directories."""
    source = tmp_path / "userdocker"
    source.mkdir()
    (source / "config.json").write_text(
        json.dumps(
            {
                "auths": {"ghcr.io": {"auth": "abc"}},
                "credsStore": "desktop",
                "credHelpers": {"123.dkr.ecr.us-west-2.amazonaws.com": "ecr-login"},
                "currentContext": "desktop-linux",
            }
        )
    )
    monkeypatch.setenv("DOCKER_CONFIG", str(source))
    monkeypatch.setattr(compose_cli, "_config_dirs", {})
    return source


_STAND_IN_HELPER = """#!/bin/sh
echo "$0 $*" >> "$(dirname "$0")/called"
cat >/dev/null
echo 'credentials not found in native keychain'
exit 1
"""


def test_remote_connections_can_use_only_explicit_registry_credentials(
    user_docker_config: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With no credential settings, the CLI would fall back to the platform's credential helper on
    PATH and send what it returns with a pull. Stand-in helpers record whether they are asked."""
    helpers = tmp_path / "helpers"
    helpers.mkdir()
    for name in ("desktop", "osxkeychain", "pass", "secretservice"):
        helper = helpers / f"docker-credential-{name}"
        helper.write_text(_STAND_IN_HELPER)
        helper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{helpers}{os.pathsep}{os.environ['PATH']}")
    no_daemon = f"unix://{tmp_path}/no-daemon.sock"

    def pull(env: dict[str, str]) -> None:
        # Credentials are looked up before the CLI contacts the daemon, so none is needed.
        subprocess.run(
            ["docker", "pull", "ghcr.io/example/nothing:1"],
            env={**env, "DOCKER_HOST": no_daemon},
            capture_output=True,
        )

    for connection in (
        DockerConnection.for_context("remote"),
        DockerConnection.for_host("tcp://10.0.0.5:2376"),
        DockerConnection(endpoint=NamedContext("remote")),
        DockerConnection(endpoint=HostUrl("ssh://me@box")),
    ):
        assert connection.credentials == "explicit_only"
        pull(connection.env)
        assert not (helpers / "called").exists(), "a platform credential helper was consulted"

    own = DockerConnection()  # the process's own daemon keeps the user's credentials
    assert own.credentials == "user"
    pull(own.env)
    assert "docker-credential-desktop get" in (helpers / "called").read_text()


@pytest.mark.anyio
async def test_a_command_cannot_override_the_connection_settings(
    user_docker_config: Path,
) -> None:
    connection = DockerConnection.for_host("tcp://10.0.0.5:2376")
    for override in ("DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT"):
        with pytest.raises(ValueError, match=override):
            await connection.run(["version"], extra_env={override: "/elsewhere"})


def test_inherited_daemon_selection_never_reaches_another_connection(
    user_docker_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_HOST", "tcp://elsewhere:2376")
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    monkeypatch.setenv("DOCKER_CERT_PATH", "/inherited/certs")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")

    by_context = DockerConnection.for_context("remote").env
    assert by_context["DOCKER_CONTEXT"] == "remote"
    assert "DOCKER_HOST" not in by_context and "DOCKER_TLS_VERIFY" not in by_context
    assert "DOCKER_CERT_PATH" not in by_context
    assert by_context["SSH_AUTH_SOCK"] == "/tmp/agent.sock"

    plain_tcp = DockerConnection.for_host("tcp://10.0.0.5:2375").env
    assert plain_tcp["DOCKER_HOST"] == "tcp://10.0.0.5:2375"
    assert "DOCKER_TLS_VERIFY" not in plain_tcp and "DOCKER_CERT_PATH" not in plain_tcp
    assert "SSH_AUTH_SOCK" not in plain_tcp

    tls = DockerConnection.for_host("tcp://10.0.0.5:2376", tls=DockerTls(Path("/certs"))).env
    assert tls["DOCKER_TLS_VERIFY"] == "1" and tls["DOCKER_CERT_PATH"] == "/certs"

    ssh = DockerConnection.for_host("ssh://me@box").env
    assert ssh["SSH_AUTH_SOCK"] == "/tmp/agent.sock" and "DOCKER_TLS_VERIFY" not in ssh


def test_contexts_created_later_are_visible(user_docker_config: Path) -> None:
    contexts = Path(DockerConnection.for_context("x").env["DOCKER_CONFIG"]) / "contexts"
    assert contexts.is_symlink() and not contexts.exists()
    (user_docker_config / "contexts" / "meta").mkdir(parents=True)
    assert (contexts / "meta").is_dir()


def test_host_gateway_reaches_the_driver_only_for_the_local_daemon(
    user_docker_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reaches = compose_cli.process_default_reaches_host_gateway
    assert reaches()
    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/forwarded.sock")
    assert not reaches()
    monkeypatch.delenv("DOCKER_HOST")
    (user_docker_config / "config.json").write_text(json.dumps({"currentContext": "remote-box"}))
    assert not reaches()
    assert not DockerConnection.for_host("unix:///var/run/docker.sock").host_gateway_reaches_driver


def test_lease_ssh_command_shares_nothing_with_the_user_ssh_setup() -> None:
    target = SshTarget(
        destination="ubuntu@203.0.113.7",
        identity_file=Path("/leases/l1/key"),
        known_hosts_file=Path("/leases/l1/known_hosts"),
        use_user_config=False,
    )
    argv = ssh_command(target, Path("/tmp/dkr-x/g1.sock"), "/var/run/docker.sock")
    options = {argv[i + 1] for i, arg in enumerate(argv) if arg == "-o"}
    assert argv[:4] == ["ssh", "-N", "-F", "/dev/null"]
    assert {
        "ControlMaster=no",
        "ControlPath=none",
        "ForwardAgent=no",
        "IdentitiesOnly=yes",
    } <= options
    assert {"StrictHostKeyChecking=yes", "UserKnownHostsFile=/leases/l1/known_hosts"} <= options
    assert argv[-3:] == ["-L", "/tmp/dkr-x/g1.sock:/var/run/docker.sock", "ubuntu@203.0.113.7"]

    user_argv = ssh_command(SshTarget("luster-1"), Path("/tmp/s.sock"), "/var/run/docker.sock")
    assert "-F" not in user_argv and "ControlMaster=no" in user_argv


@pytest.mark.anyio
async def test_host_gateway_placement_is_refused_on_a_daemon_not_known_to_be_local() -> None:
    spec = compose_spec(
        "services:\n  a:\n    image: alpine@sha256:" + "ab" * 32 + "\n    network_mode: none\n"
    )
    provider = DockerProvider(proxy_placement="host_gateway", connection=DockerConnection())
    with pytest.raises(UnsupportedCapabilityError, match="host_gateway"):
        await provider.start(spec)


@pytest.mark.anyio
async def test_wait_for_exit_returns_none_only_for_a_container_that_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stderr = "Error response from daemon: No such container: c1"

    async def fake_run(self: object, args: Sequence[str], **_: object) -> tuple[int, str, str]:
        return 1, "", stderr

    monkeypatch.setattr(DockerConnection, "run", fake_run)
    wait_for_exit = docker_module._wait_for_exit  # pyright: ignore[reportPrivateUsage]
    assert await wait_for_exit(DockerConnection(), "c1") is None
    stderr = "Cannot connect to the Docker daemon at unix:///var/run/docker.sock"
    with pytest.raises(DockerCommandError):
        await wait_for_exit(DockerConnection(), "c1")


@pytest.mark.anyio
async def test_a_failed_start_cleans_up_every_network_and_keeps_its_own_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The first network is created; the reply for the second is lost, so it may exist too.
    Removing the first then times out, which must not stop the second's removal or replace the
    start's own error."""
    removals: list[str] = []

    async def no_requirements(connection: object) -> None:
        return None

    async def platform(connection: object) -> str:
        return "linux/arm64"

    async def images_present(connection: object, references: object) -> bool:
        return True

    async def fake_run(self: object, args: Sequence[str], **_: object) -> tuple[int, str, str]:
        command, name = list(args[:2]), args[-1]
        if command == ["network", "create"]:
            if name.endswith("second"):
                raise DockerConnectionLost("fake-target", 1, "the tunnel process exited")
            return 0, "", ""
        if command == ["network", "inspect"]:
            return 0, json.dumps([{"IPAM": {"Config": [{"Subnet": "172.30.0.0/24"}]}}]), ""
        if command == ["network", "rm"]:
            removals.append(name)
            if name.endswith("first"):
                raise TimeoutError
            return 1, "", f"Error response from daemon: network {name} not found"
        return 0, "", ""

    monkeypatch.setattr(docker_module, "_ensure_requirements", no_requirements)
    monkeypatch.setattr(docker_module, "_platform", platform)
    monkeypatch.setattr(docker_module, "_images_present", images_present)
    monkeypatch.setattr(DockerConnection, "run", fake_run)
    spec = compose_spec(
        "services:\n  a:\n    image: alpine@sha256:" + "ab" * 32 + "\n"
        "    networks: [first, second]\n"
        "networks:\n  first: {internal: true}\n  second: {internal: true}\n"
    )
    with pytest.raises(DockerConnectionLost):
        await DockerProvider(connection=DockerConnection()).start(spec)
    assert sorted(name.rsplit("-", 1)[-1] for name in removals) == ["first", "second"]
    assert "left resources behind" in caplog.text and "timed out" in caplog.text


# --- tunnel generations, with stand-in forwarders -------------------------------------------------

_LISTEN = (
    "import os, socket, sys, time\n"
    "open(sys.argv[1] + '.pid', 'w').write(str(os.getpid()))\n"
    "s = socket.socket(socket.AF_UNIX)\n"
    "s.bind(sys.argv[1])\n"
    "s.listen()\n"
    "time.sleep(1e6)\n"
)
_FAIL = "import sys\nsys.stderr.write(sys.argv[2])\nsys.exit(255)\n"


class _Forwarders:
    """Scripted forwarders: each attempt runs the next behaviour (`listen`, or a failure whose
    stderr is the given text); the last one repeats."""

    def __init__(self, *behaviours: str) -> None:
        self.behaviours = behaviours
        self.started = 0

    def command(self, socket_path: Path) -> list[str]:
        behaviour = self.behaviours[min(self.started, len(self.behaviours) - 1)]
        self.started += 1
        if behaviour == "listen":
            return [sys.executable, "-c", _LISTEN, str(socket_path)]
        return [sys.executable, "-c", _FAIL, str(socket_path), behaviour]


async def _answers(docker_host: str) -> str:
    return "daemon-1"


async def _kill(generation: TunnelGeneration) -> None:
    """Kill the generation's forwarder and wait until the tunnel has noticed."""
    pid = int(Path(f"{generation.socket_path}.pid").read_text())
    os.kill(pid, signal.SIGKILL)
    assert await generation.wait_lost(5.0)


@contextlib.asynccontextmanager
async def _tunnel(
    forwarders: _Forwarders,
    policy: ReconnectPolicy = ReconnectPolicy(
        max_attempts=3, initial_backoff_s=0.01, connect_timeout_s=10.0
    ),
    **kwargs: object,
) -> AsyncIterator[SocketTunnel]:
    directory = Path(tempfile.mkdtemp(prefix="dkr-test-", dir="/tmp"))
    async with anyio.create_task_group() as task_group:
        tunnel = SocketTunnel(
            target="fake-target",
            command=forwarders.command,
            directory=directory,
            probe=_answers,
            task_group=task_group,
            policy=policy,
            **kwargs,  # type: ignore[arg-type]
        )
        try:
            yield tunnel
        finally:
            await tunnel.aclose()


@pytest.mark.anyio
async def test_a_lost_generation_is_replaced_by_the_next_caller() -> None:
    forwarders = _Forwarders("listen")
    reconnects: list[None] = []

    async def before_reconnect() -> None:
        reconnects.append(None)

    async with _tunnel(forwarders, before_reconnect=before_reconnect) as tunnel:
        first = await tunnel.start()
        assert await tunnel.admit() is first and reconnects == []
        await _kill(first)
        assert first.lost is not None and first.lost.generation == first.number
        assert not first.lost.permanent

        admitted: list[TunnelGeneration] = []

        async def admit() -> None:
            admitted.append(await tunnel.admit())

        async with anyio.create_task_group() as task_group:
            for _ in range(3):
                task_group.start_soon(admit)
        assert len({generation.number for generation in admitted}) == 1, "one reconnection"
        assert admitted[0].number > first.number and admitted[0].socket_path != first.socket_path
        assert forwarders.started == 2 and reconnects == [None]


@pytest.mark.anyio
async def test_a_reconnect_to_the_wrong_target_is_refused_for_good() -> None:
    checks = 0

    async def identity_check(docker_host: str) -> None:
        nonlocal checks
        checks += 1
        if checks > 1:
            raise TargetMismatchError("incarnation 7, expected 6")

    forwarders = _Forwarders("listen")
    async with _tunnel(forwarders, identity_check=identity_check) as tunnel:
        await _kill(await tunnel.start())
        with pytest.raises(DockerConnectionLost, match="incarnation 7") as raised:
            await tunnel.admit()
        assert raised.value.permanent
        with pytest.raises(DockerConnectionLost):
            await tunnel.admit()
        assert forwarders.started == 2, "no further attempts after a mismatch"


@pytest.mark.anyio
async def test_an_authentication_failure_ends_reconnection_at_once() -> None:
    forwarders = _Forwarders("listen", "ubuntu@host: Permission denied (publickey).")
    async with _tunnel(forwarders) as tunnel:
        await _kill(await tunnel.start())
        with pytest.raises(DockerConnectionLost, match="Permission denied") as raised:
            await tunnel.admit()
        assert raised.value.permanent and forwarders.started == 2


@pytest.mark.anyio
async def test_reconnection_gives_up_after_its_budget() -> None:
    forwarders = _Forwarders("listen", "connect to host 203.0.113.7 port 22: Connection refused")
    async with _tunnel(forwarders) as tunnel:
        await _kill(await tunnel.start())
        with pytest.raises(DockerConnectionLost, match="3 attempt") as raised:
            await tunnel.admit()
        assert raised.value.permanent and forwarders.started == 4


@pytest.mark.anyio
async def test_a_stream_on_a_lost_generation_fails_with_the_loss(tmp_path: Path) -> None:
    generation = TunnelGeneration(1, tmp_path / "g1.sock")
    process = await anyio.open_process(["cat"])
    stream = DockerProcess(process, tmp_path / "stderr", generation)
    await stream.send(b"ping")
    assert await stream.receive() == b"ping"
    generation.mark_lost(DockerConnectionLost("fake-target", 1, "the tunnel process exited"))
    with pytest.raises(DockerConnectionLost, match="generation 1"):
        await stream.receive()
    await stream.aclose()

    healthy = DockerProcess(await anyio.open_process(["true"]), tmp_path / "stderr", None)
    with pytest.raises(anyio.EndOfStream):
        await healthy.receive()
    await healthy.aclose()


@pytest.fixture
def forwarded(monkeypatch: pytest.MonkeyPatch) -> _Forwarders:
    """Stand-in forwarders for `forwarded_socket_connection`, whose sockets count as answering."""

    async def answers(env: object, docker_host: str) -> str:
        return "daemon-1"

    monkeypatch.setattr(remote, "probe_daemon", answers)
    return _Forwarders("listen")


@pytest.mark.anyio
async def test_an_error_in_a_forwarded_connections_block_comes_out_as_itself(
    forwarded: _Forwarders,
) -> None:
    """The tunnel's task group would wrap it in an exception group; callers catch it bare."""
    lost = DockerConnectionLost("fake-target", 1, "the tunnel process exited")
    with pytest.raises(DockerConnectionLost) as raised:
        async with forwarded_socket_connection(forwarded.command, target="fake-target"):
            raise lost
    assert raised.value is lost
    assert not isinstance(raised.value.__context__, BaseExceptionGroup)


@pytest.mark.anyio
async def test_a_cancelled_forwarded_connection_block_is_just_cancelled(
    forwarded: _Forwarders,
) -> None:
    with anyio.move_on_after(0.2) as scope:
        async with forwarded_socket_connection(forwarded.command, target="fake-target"):
            await anyio.sleep_forever()
    assert scope.cancelled_caught


@pytest.mark.anyio
async def test_a_command_timeout_covers_waiting_for_a_reconnection() -> None:
    async def slow_hook() -> None:
        await anyio.sleep(30)

    async with _tunnel(_Forwarders("listen"), before_reconnect=slow_hook) as tunnel:
        await _kill(await tunnel.start())
        connection = DockerConnection(endpoint=ForwardedSocket(tunnel))
        with anyio.fail_after(5):
            with pytest.raises(TimeoutError):
                await connection.run(["version"], timeout_s=0.3)


@pytest.mark.anyio
async def test_a_caller_giving_up_does_not_stop_the_reconnection() -> None:
    hook_calls = 0

    async def hook() -> None:
        nonlocal hook_calls
        hook_calls += 1
        await anyio.sleep(0.5)

    forwarders = _Forwarders("listen")
    async with _tunnel(forwarders, before_reconnect=hook) as tunnel:
        first = await tunnel.start()
        await _kill(first)
        with anyio.move_on_after(0.1):
            await tunnel.admit()
        generation = await tunnel.admit()
        assert generation.number > first.number
        assert hook_calls == 1 and forwarders.started == 2, "one reconnection, not restarted"


@pytest.mark.anyio
async def test_an_unexpected_hook_error_is_one_failed_attempt_not_a_crash() -> None:
    hook_calls = 0

    async def flaky() -> None:
        nonlocal hook_calls
        hook_calls += 1
        if hook_calls == 1:
            raise KeyError("a bug in the hook")

    forwarders = _Forwarders("listen")
    async with _tunnel(forwarders, before_reconnect=flaky) as tunnel:
        first = await tunnel.start()
        await _kill(first)
        generation = await tunnel.admit()
        assert generation.number > first.number and hook_calls == 2


@pytest.mark.anyio
async def test_hooks_that_hang_cannot_outlast_the_reconnection_budget() -> None:
    async def hang() -> None:
        await anyio.sleep(3600)

    per_attempt = ReconnectPolicy(max_attempts=2, initial_backoff_s=0.01, attempt_timeout_s=0.2)
    async with _tunnel(_Forwarders("listen"), per_attempt, before_reconnect=hang) as tunnel:
        await _kill(await tunnel.start())
        with anyio.fail_after(5):
            with pytest.raises(DockerConnectionLost, match="longer than 0.2s"):
                await tunnel.admit()

    overall = ReconnectPolicy(max_attempts=5, attempt_timeout_s=60.0, max_wall_s=0.3)
    async with _tunnel(_Forwarders("listen"), overall, before_reconnect=hang) as tunnel:
        await _kill(await tunnel.start())
        with anyio.fail_after(5):
            with pytest.raises(DockerConnectionLost, match="within 0.3s") as raised:
                await tunnel.admit()
        assert raised.value.permanent


@pytest.mark.anyio
@pytest.mark.parametrize("reconnection", ["queued", "running"])
async def test_closing_during_a_reconnection_stops_it_and_returns_promptly(
    reconnection: str,
) -> None:
    hook_calls = 0

    async def slow_hook() -> None:
        nonlocal hook_calls
        hook_calls += 1
        await anyio.sleep(30)

    forwarders = _Forwarders("listen")
    outcome: list[BaseException] = []

    async def waiter(tunnel: SocketTunnel) -> None:
        try:
            await tunnel.admit()
        except DockerConnectionLost as exc:
            outcome.append(exc)

    with anyio.fail_after(5):  # covers the tunnel's exit, which waits for its tasks
        async with _tunnel(forwarders, before_reconnect=slow_hook) as tunnel:
            first = await tunnel.start()
            await _kill(first)
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(waiter, tunnel)
                await anyio.sleep(0)  # the waiter schedules the reconnection
                if reconnection == "running":
                    while hook_calls == 0:
                        await anyio.sleep(0.01)
                await tunnel.aclose()
    assert outcome and isinstance(outcome[0], DockerConnectionLost) and outcome[0].permanent
    assert forwarders.started == 1, "no forwarder started after closing"
    assert not first.socket_path.parent.exists()


def test_explicit_registry_credentials_answer_for_their_registry_only() -> None:
    """What a push given `registry_auth` sees: its CLI configuration routes exactly that registry
    to a helper holding the token, every other registry to the empty store, and the whole thing
    is gone once the command ends."""
    import json
    import subprocess

    from behaviors.rollouts.agents.containers import compose_cli

    auth = compose_cli.RegistryAuth("111122223333.dkr.ecr.us-west-2.amazonaws.com", "AWS", "tok")
    assert "tok" not in repr(auth)
    base = compose_cli.base_environment("explicit_only")
    with compose_cli._explicit_credentials(base, auth) as env:  # pyright: ignore[reportPrivateUsage]
        config_dir = Path(env["DOCKER_CONFIG"])
        config = json.loads((config_dir / "config.json").read_text())
        assert config == {
            "credsStore": "behaviors-none",
            "credHelpers": {auth.registry: "behaviors-explicit"},
        }

        def ask(server: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["docker-credential-behaviors-explicit", "get"],
                input=server + "\n",
                env=env,
                capture_output=True,
                text=True,
            )

        for server in (auth.registry, f"https://{auth.registry}"):
            answer = ask(server)
            assert answer.returncode == 0 and json.loads(answer.stdout) == {
                "Username": "AWS",
                "Secret": "tok",
            }
        assert ask("registry-1.docker.io").returncode != 0
    assert not config_dir.exists()


@pytest.mark.anyio
async def test_explicit_registry_credentials_never_change_which_daemon_a_command_reaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's current context selects the process's daemon. A command given its own CLI
    configuration (for registry credentials) must still reach it, not the default daemon."""
    import json
    import subprocess

    from behaviors.rollouts.agents.containers import compose_cli

    config = tmp_path / "docker-config"
    config.mkdir()
    env = {**os.environ, "DOCKER_CONFIG": str(config)}
    env.pop("DOCKER_HOST", None)
    env.pop("DOCKER_CONTEXT", None)
    subprocess.run(
        ["docker", "context", "create", "review-target", "--docker", "host=unix:///nonexistent"],
        env=env,
        check=True,
        capture_output=True,
    )
    (config / "config.json").write_text(json.dumps({"currentContext": "review-target"}))
    monkeypatch.setenv("DOCKER_CONFIG", str(config))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(compose_cli, "_config_dirs", {})
    connection = compose_cli.DockerConnection()
    auth = compose_cli.RegistryAuth("registry.example", "AWS", "token")
    plain = await connection.check(["context", "show"])
    with_credentials = await connection.check(["context", "show"], registry_auth=auth)
    assert plain.strip() == with_credentials.strip() == "review-target"
