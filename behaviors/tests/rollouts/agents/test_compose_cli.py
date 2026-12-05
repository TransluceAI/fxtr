"""Unit tests for the controlled `docker` CLI environment (`containers/compose_cli.py`) that
need neither the CLI nor a daemon: what a module-owned client configuration keeps from the
user's, and what a long-lived process's stream leaves behind."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import anyio
import pytest

from behaviors.rollouts.agents.containers import ContainerError, DockerConnection, compose_cli
from behaviors.rollouts.agents.containers.compose_cli import DockerProcess, docker_config_dir

pytestmark = pytest.mark.anyio

_USER_CONFIG = {
    "auths": {"registry.example": {"auth": "c2VjcmV0"}},
    "credsStore": "osxkeychain",
    "credHelpers": {"gcr.io": "gcloud"},
    "currentContext": "desktop-linux",
    "proxies": {"default": {"httpProxy": "http://user:password@proxy:3128"}},
    "cliPluginsExtraDirs": ["/opt/homebrew/lib/docker/cli-plugins"],
}


@pytest.fixture
def user_docker_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A user client configuration of our own, and no owned configuration built from another."""
    source = tmp_path / "user-docker"
    source.mkdir()
    (source / "config.json").write_text(json.dumps(_USER_CONFIG), encoding="utf-8")
    monkeypatch.setenv("DOCKER_CONFIG", str(source))
    monkeypatch.setattr(compose_cli, "_config_dirs", {})
    return source


def _owned_config(credentials: compose_cli.CredentialPolicy) -> dict[str, object]:
    return json.loads((docker_config_dir(credentials) / "config.json").read_text(encoding="utf-8"))


def test_a_configuration_without_credentials_still_finds_the_users_plugins(
    user_docker_config: Path,
) -> None:
    # Homebrew installs `docker compose` and `docker buildx` outside `~/.docker/cli-plugins`,
    # and the CLI finds them only through this setting.
    assert _owned_config("explicit_only") == {
        "credsStore": "behaviors-none",
        "cliPluginsExtraDirs": ["/opt/homebrew/lib/docker/cli-plugins"],
    }


def test_the_users_own_configuration_loses_only_its_proxies(user_docker_config: Path) -> None:
    expected = {key: value for key, value in _USER_CONFIG.items() if key != "proxies"}
    assert _owned_config("user") == expected


async def test_closing_a_process_stream_removes_its_stderr_file_and_keeps_the_tail(
    tmp_path: Path,
) -> None:
    stderr_path = tmp_path / "process.stderr"
    with stderr_path.open("wb") as stderr_file:
        process = await anyio.open_process(
            [sys.executable, "-c", "import sys; sys.stderr.write('dial failed: refused\\n')"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
        )
    stream = DockerProcess(process, stderr_path)
    assert await stream.client_exit_code(30.0) == 0
    assert stream.stderr_tail() == "dial failed: refused\n"
    await stream.aclose()
    assert not stderr_path.exists()
    assert stream.stderr_tail() == "dial failed: refused\n"
    await stream.aclose()  # closing twice is fine


async def test_a_process_that_cannot_start_leaves_no_stderr_file(
    user_docker_config: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch = tmp_path / "scratch"
    empty_path = tmp_path / "empty-path"
    scratch.mkdir()
    empty_path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setenv("PATH", str(empty_path))
    connection = DockerConnection()
    with pytest.raises(ContainerError, match="not installed or not on PATH"):
        await connection.open_process(["exec", "-i", "container", "true"])
    assert list(scratch.glob("docker-process-*")) == []
