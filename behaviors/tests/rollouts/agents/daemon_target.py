"""The Docker daemon the integration suites run against.

`BEHAVIORS_TEST_DOCKER` selects it:

* unset: the process's own daemon;
* `dind`: a Docker-in-Docker container on the local daemon, reached over SSH (built from
  `fixtures/dind_sshd`). It is a separate daemon with its own image store, networks and
  platform view, so the suites see the driver's daemon and the test daemon diverge as they would
  with a remote host;
* `ssh://user@host[:port]`: a real remote daemon; `BEHAVIORS_TEST_DOCKER_SSH_KEY` names the
  private key, otherwise the user's ssh configuration applies.

For both SSH cases one `ssh -L` serves the daemon's socket locally for the whole session. Providers
reach it through `DockerConnection.for_host`, synchronous helpers through `docker()` with
`DOCKER_HOST` set. Losing and re-establishing a tunnel is tested separately
(`test_remote_docker_integration.py`).
"""

import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from behaviors.rollouts.agents.containers import DockerConnection, SshTarget
from behaviors.rollouts.agents.containers.compose_cli import default_connection
from behaviors.rollouts.agents.containers.remote import ssh_command

_DIND_CONTEXT = Path(__file__).with_name("fixtures") / "dind_sshd"
_DIND_IMAGE = "behaviors-test-dind-sshd:latest"
_READY_TIMEOUT_S = 120.0


@dataclass
class DaemonUnderTest:
    """The daemon under test.

    Attributes:
        docker_host: Its `DOCKER_HOST`, or None for the process's own daemon.
        ssh: How to reach its host over SSH, when it has one.
        remote_socket: The daemon's socket path on that host.
    """

    docker_host: str | None = None
    ssh: SshTarget | None = None
    remote_socket: str = "/var/run/docker.sock"
    _connection: DockerConnection | None = field(default=None, repr=False)

    @property
    def is_remote(self) -> bool:
        return self.docker_host is not None

    def env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.docker_host is not None:
            env["DOCKER_HOST"] = self.docker_host
            env.pop("DOCKER_CONTEXT", None)
        return env

    def docker(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        """Run a docker CLI command against this daemon, synchronously."""
        return subprocess.run(
            ["docker", *args], env=self.env(), capture_output=True, text=True, check=check
        )

    def connection(self) -> DockerConnection:
        """The connection providers in the suites use (one per session, so the toolchain check
        and build canary run once)."""
        if self.docker_host is None:
            return default_connection()
        if self._connection is None:
            self._connection = DockerConnection.for_host(self.docker_host)
        return self._connection


_current = DaemonUnderTest()


def daemon_under_test() -> DaemonUnderTest:
    return _current


def requires_local_daemon(reason: str) -> None:
    """Skip the calling test unless the daemon under test is the process's own."""
    if _current.is_remote:
        pytest.skip(f"needs the local daemon: {reason}")


@contextmanager
def selected_test_daemon() -> Iterator[DaemonUnderTest]:
    """Start (and finally stop) the daemon `BEHAVIORS_TEST_DOCKER` selects."""
    global _current
    selection = os.environ.get("BEHAVIORS_TEST_DOCKER", "")
    if not selection:
        yield _current
        return
    workdir = Path(tempfile.mkdtemp(prefix="dkt-", dir="/tmp"))
    try:
        if selection == "dind":
            with _dind(workdir) as target:
                with _forwarded(workdir, target) as daemon:
                    _current = daemon
                    yield daemon
        elif selection.startswith("ssh://"):
            destination, _, port = selection.removeprefix("ssh://").partition(":")
            key = os.environ.get("BEHAVIORS_TEST_DOCKER_SSH_KEY")
            target = SshTarget(
                destination,
                port=int(port) if port else None,
                identity_file=Path(key) if key else None,
            )
            with _forwarded(workdir, target) as daemon:
                _current = daemon
                yield daemon
        else:
            raise ValueError(f"BEHAVIORS_TEST_DOCKER={selection!r}: expected `dind` or ssh://...")
    finally:
        _current = DaemonUnderTest()
        shutil.rmtree(workdir, ignore_errors=True)


@contextmanager
def _dind(workdir: Path) -> Iterator[SshTarget]:
    """A dind+sshd container on the local daemon, with a fresh key and its host key recorded."""
    subprocess.run(
        ["docker", "build", "--quiet", "--tag", _DIND_IMAGE, str(_DIND_CONTEXT)],
        check=True,
        capture_output=True,
    )
    key = workdir / "id_ed25519"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
        check=True,
        capture_output=True,
    )
    container = subprocess.run(
        [
            "docker",
            "run",
            "--detach",
            "--privileged",
            "--publish",
            "127.0.0.1::22",
            "--env",
            f"AUTHORIZED_KEY={key.with_suffix('.pub').read_text().strip()}",
            _DIND_IMAGE,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    try:
        mapped = subprocess.run(
            ["docker", "port", container, "22/tcp"], check=True, capture_output=True, text=True
        ).stdout.split()[0]
        port = int(mapped.rsplit(":", 1)[1])
        known_hosts = workdir / "known_hosts"
        deadline = time.monotonic() + _READY_TIMEOUT_S
        while True:
            scanned = subprocess.run(
                ["ssh-keyscan", "-p", str(port), "127.0.0.1"], capture_output=True, text=True
            )
            if scanned.returncode == 0 and scanned.stdout.strip():
                known_hosts.write_text(scanned.stdout)
                break
            if time.monotonic() > deadline:
                raise RuntimeError("the dind container's sshd never answered")
            time.sleep(0.5)
        yield SshTarget(
            "root@127.0.0.1",
            port=port,
            identity_file=key,
            known_hosts_file=known_hosts,
            use_user_config=False,
        )
    finally:
        subprocess.run(["docker", "rm", "--force", "--volumes", container], capture_output=True)


@contextmanager
def _forwarded(workdir: Path, target: SshTarget) -> Iterator[DaemonUnderTest]:
    """One `ssh -L` for the session, and a daemon that answers through it."""
    local_socket = workdir / "docker.sock"
    remote_socket = "/var/run/docker.sock"
    stderr = (workdir / "ssh.stderr").open("wb")
    tunnel = subprocess.Popen(
        ssh_command(target, local_socket, remote_socket),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=stderr,
    )
    daemon = DaemonUnderTest(f"unix://{local_socket}", target, remote_socket)
    try:
        deadline = time.monotonic() + _READY_TIMEOUT_S
        while daemon.docker("info", "--format", "{{.ID}}", check=False).returncode != 0:
            if tunnel.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(
                    "the test daemon never answered: "
                    + (workdir / "ssh.stderr").read_text(errors="replace")
                )
            time.sleep(0.5)
        yield daemon
    finally:
        tunnel.terminate()
        tunnel.wait(timeout=10)
        stderr.close()
