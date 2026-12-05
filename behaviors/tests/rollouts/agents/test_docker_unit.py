"""Unit tests for the Docker provider that don't need a Docker daemon."""

import json
from collections.abc import Sequence
from pathlib import Path

import anyio
import pytest

from behaviors.rollouts.agents.containers import (
    ContainerError,
    DockerConnection,
    DockerProvider,
    HostGatewayProxyPlacement,
    InContainerProxyPlacement,
    PreparedEnvironment,
    ProviderPolicy,
    ServiceStartError,
)
from behaviors.rollouts.agents.containers import docker as docker_module
from behaviors.rollouts.agents.containers.docker import (
    DockerEnvironment,
    _parse_ps,  # pyright: ignore[reportPrivateUsage]
    image_tag,
    layer_tag,
    service_images,
)
from behaviors.rollouts.agents.containers.policy import admit

from .env_specs import compose_spec


def test_parse_ps_reads_one_object_per_line() -> None:
    output = (
        '{"Service":"job","State":"exited","Health":"","ExitCode":3,"ID":"aaa","Name":"p-job-1"}\n'
        '{"Service":"keep","State":"running","Health":"healthy","ExitCode":0,"ID":"bbb","Name":"p-keep-1"}\n\n'
    )
    rows = _parse_ps(output)
    assert rows["job"].exit_code == 3 and rows["job"].state == "exited"
    assert rows["keep"].health == "healthy" and rows["keep"].container_id == "bbb"
    assert _parse_ps("") == {}


def test_image_tag_covers_the_platform() -> None:
    spec = compose_spec(
        "services:\n  a:\n    build: ./a\n    x-egress: full\n",
        {"a/Dockerfile": b"FROM alpine@sha256:" + b"ab" * 32 + b"\n"},
    )
    build = spec.compose.services["a"].build
    assert build is not None
    arm = image_tag(spec, build, "linux/arm64")
    assert arm.startswith("agent-env:") and arm == image_tag(spec, build, "linux/arm64")
    assert arm != image_tag(spec, build, "linux/amd64")


def test_image_tags_change_with_the_build_policy_and_frontend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = compose_spec(
        "services:\n  a:\n    build: ./a\n    x-egress: full\n    x-layer: ./layer\n",
        {
            "a/Dockerfile": b"FROM alpine@sha256:" + b"ab" * 32 + b"\n",
            "layer/Dockerfile": b"RUN true\n",
        },
    )
    service = spec.compose.services["a"]
    assert service.build is not None and service.layer is not None
    before = image_tag(spec, service.build, "linux/arm64")
    layered_before = layer_tag(before, spec, service.layer, "linux/arm64")
    assert service_images(spec, "linux/arm64") == {"a": layered_before}
    # An image built under an older policy or frontend is not the same image.
    monkeypatch.setattr(docker_module, "BUILD_POLICY_VERSION", 999)
    assert image_tag(spec, service.build, "linux/arm64") != before
    monkeypatch.setattr(
        docker_module, "DOCKERFILE_FRONTEND", "docker/dockerfile:1@sha256:" + "00" * 32
    )
    assert layer_tag(before, spec, service.layer, "linux/arm64") != layered_before


def test_service_images_layer_onto_pinned_images_too() -> None:
    alpine = "alpine@sha256:" + "ab" * 32
    spec = compose_spec(
        f"services:\n  a:\n    image: {alpine}\n    x-egress: full\n    x-layer: ./layer\n"
        f"  b:\n    image: {alpine}\n    x-egress: full\n",
        {"layer/Dockerfile": b"RUN true\n"},
    )
    images = service_images(spec, "linux/arm64")
    assert images["b"] == alpine and images["a"].startswith("agent-env:")


@pytest.mark.anyio
async def test_start_rejects_unknown_may_exit_before_touching_docker() -> None:
    from behaviors.rollouts.agents.containers import DockerProvider

    spec = compose_spec(
        "services:\n  a:\n    image: alpine@sha256:" + "ab" * 32 + "\n    x-egress: full\n"
    )
    with pytest.raises(ValueError, match="may_exit"):
        await DockerProvider().start(spec, may_exit=frozenset({"nope"}))


@pytest.mark.anyio
async def test_the_policy_canary_runs_only_when_something_has_to_be_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Starting or building an environment whose images are all present needs no builder, so the
    canary (which fetches the frontend image) must not run then; the first real build runs it."""
    present = True

    async def fake_images_present(connection: object, references: object) -> bool:
        return present

    async def no_requirements(connection: object) -> None:
        return None

    async def platform(connection: object) -> str:
        return "linux/arm64"

    async def canary(connection: object) -> None:
        raise ContainerError("canary ran")

    monkeypatch.setattr(docker_module, "_images_present", fake_images_present)
    monkeypatch.setattr(docker_module, "_ensure_requirements", no_requirements)
    monkeypatch.setattr(docker_module, "_platform", platform)
    monkeypatch.setattr(docker_module, "_check_build_policy_enforcement", canary)
    spec = compose_spec(
        "services:\n  a:\n    build: ./a\n    x-egress: full\n",
        {"a/Dockerfile": b"FROM alpine@sha256:" + b"ab" * 32 + b"\n"},
    )
    provider = DockerProvider(policy=ProviderPolicy(allow_full=True), connection=DockerConnection())
    await provider.build(spec)  # everything present: no build, no canary
    present = False
    with pytest.raises(ContainerError, match="canary ran"):
        await provider.build(spec)


@pytest.mark.anyio
async def test_exec_timeout_kills_the_marked_processes_as_the_same_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On timeout the container is asked, as the command's user, to kill every process carrying
    the token the command was given; without a timeout no token is added at all."""
    calls: list[list[str]] = []

    async def fake_run_docker(
        self: object,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        extra_env: object = None,
        registry_auth: object = None,
    ) -> tuple[int, str, str]:
        calls.append(list(args))
        if args[0] == "exec" and args[-1] == "slow":
            raise TimeoutError
        return 0, "", ""

    monkeypatch.setattr(DockerConnection, "run", fake_run_docker)
    container = docker_module.DockerContainer(
        container_id="c1", name="c1", connection=DockerConnection()
    )
    with pytest.raises(docker_module.ExecTimeoutError):
        await container.exec(["slow"], user="1000:1000", timeout_s=0.5)
    started, killer = calls
    token_args = [arg for arg in started if arg.startswith("EXEC_TOKEN=")]
    assert len(token_args) == 1 and len(token_args[0]) == len("EXEC_TOKEN=") + 32
    token = token_args[0].split("=", 1)[1]
    assert killer[:3] == ["exec", "--user", "1000:1000"], "killed as the command's own user"
    assert killer[-3:] == ["sh", "EXEC_TOKEN", token] and killer[3:6] == ["c1", "sh", "-c"]
    assert "kill -9" in killer[6]

    calls.clear()
    await container.exec(["quick"])
    (plain,) = calls
    assert not any(arg.startswith("EXEC_TOKEN=") for arg in plain), "no timeout, no token"


@pytest.mark.anyio
async def test_a_cancelled_tagged_exec_is_cleaned_up_before_the_cancellation_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    async def fake_run_docker(
        self: object,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        extra_env: object = None,
        registry_auth: object = None,
    ) -> tuple[int, str, str]:
        calls.append(list(args))
        if args[-1] == "slow":
            await anyio.sleep_forever()
        return 0, "", ""

    monkeypatch.setattr(DockerConnection, "run", fake_run_docker)
    container = docker_module.DockerContainer(
        container_id="c1", name="c1", connection=DockerConnection()
    )
    with anyio.move_on_after(0.05) as scope:
        await container.exec(["slow"], timeout_s=30.0)
    assert scope.cancelled_caught
    started, killer = calls
    token = next(arg for arg in started if arg.startswith("EXEC_TOKEN=")).split("=", 1)[1]
    assert killer[-3:] == ["sh", "EXEC_TOKEN", token], "cleaned up under the cancelled scope"

    calls.clear()
    with anyio.move_on_after(0.05):
        await container.exec(["slow"])  # no timeout: untagged, so nothing to clean up
    assert [call[-1] for call in calls] == ["slow"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cleanup_exit", "reported"),
    [
        (0, "found no tagged process left"),
        (2, "still appearing or could not be killed after 10 cleanup passes"),
        (3, "lacks `tr` or `grep`"),
        (127, "the cleanup exited 127"),
    ],
)
async def test_exec_timeout_reports_whether_the_cleanup_was_complete(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cleanup_exit: int,
    reported: str,
) -> None:
    async def fake_run_docker(
        self: object,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        extra_env: object = None,
        registry_auth: object = None,
    ) -> tuple[int, str, str]:
        if args[-1] == "slow":
            raise TimeoutError
        return cleanup_exit, "", "sh: not found"

    monkeypatch.setattr(DockerConnection, "run", fake_run_docker)
    container = docker_module.DockerContainer(
        container_id="c1", name="c1", connection=DockerConnection()
    )
    with caplog.at_level("WARNING"), pytest.raises(docker_module.ExecTimeoutError) as excinfo:
        await container.exec(["slow"], timeout_s=0.5)
    assert reported in str(excinfo.value)
    warned = any("may still be running" in record.message for record in caplog.records)
    assert warned == (cleanup_exit != 0), "a warning exactly when the cleanup was incomplete"


@pytest.mark.anyio
async def test_start_checks_the_docker_toolchain_before_anything_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    async def fake_run_docker(
        self: object,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        extra_env: object = None,
        registry_auth: object = None,
    ) -> tuple[int, str, str]:
        calls.append(list(args))
        return 0, "", ""

    async def too_old(connection: object) -> None:
        raise ContainerError("Docker 26.1.4 is too old")

    monkeypatch.setattr(DockerConnection, "run", fake_run_docker)
    monkeypatch.setattr(docker_module, "_ensure_requirements", too_old)
    spec = compose_spec(
        "services:\n  a:\n    image: alpine@sha256:" + "ab" * 32 + "\n    x-egress: full\n"
    )
    with pytest.raises(ContainerError, match="too old"):
        await DockerProvider(policy=ProviderPolicy(allow_full=True)).start(spec)
    assert calls == [], "the image shortcut must not run ahead of the toolchain check"


def test_host_gateway_placement_opens_the_port_only_behind_an_allowlist_sidecar(
    tmp_path: Path,
) -> None:
    """Only the allowlist sidecar redirects TCP through gost; an unrestricted uplink reaches the
    host gateway directly, and its sidecar has no redirect chain for an exemption to go into."""
    alpine = "alpine@sha256:" + "ab" * 32
    spec = compose_spec(
        f"services:\n  open:\n    image: {alpine}\n    x-egress: full\n"
        f"  filtered:\n    image: {alpine}\n    x-egress: {{allow: [example.com]}}\n"
        f"  closed:\n    image: {alpine}\n    network_mode: none\n"
    )
    policy = ProviderPolicy(egress_ceiling=frozenset({"example.com"}), allow_full=True)

    def environment(mode: docker_module.ProxyPlacementMode) -> DockerEnvironment:
        return DockerEnvironment(
            project="p",
            project_dir=tmp_path,
            tree_dir=tmp_path / "tree",
            generated_file=tmp_path / "compose.generated.yaml",
            spec=spec,
            admitted=admit(spec, policy),
            may_exit=frozenset(),
            proxy_placement_mode=mode,
            listener_port=8971,
            start_timeout_s=5.0,
            connection=DockerConnection(),
        )

    host_gateway = environment("host_gateway")
    filtered = host_gateway.proxy_placement("filtered")
    assert isinstance(filtered, HostGatewayProxyPlacement) and filtered.open_port is not None
    unrestricted = host_gateway.proxy_placement("open")
    assert isinstance(unrestricted, HostGatewayProxyPlacement) and unrestricted.open_port is None
    # A service with no route out cannot reach the host gateway at all: the listener serves it.
    assert isinstance(host_gateway.proxy_placement("closed"), InContainerProxyPlacement)
    in_container = environment("in_container")
    assert isinstance(in_container.proxy_placement("filtered"), InContainerProxyPlacement)


@pytest.mark.anyio
async def test_profiled_service_starts_only_after_its_sidecar_is_healthy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The deterministic form of the startup race: the sidecar reports `starting` for a while,
    and the workload's `up --no-deps` must not be issued until it has reported `healthy`."""
    alpine = "alpine@sha256:" + "ab" * 32
    spec = compose_spec(
        f"services:\n  agent:\n    image: {alpine}\n    x-egress: full\n"
        f"  worker:\n    image: {alpine}\n    profiles: [later]\n"
        "    x-egress: {allow: [example.com]}\n"
    )
    policy = ProviderPolicy(egress_ceiling=frozenset({"example.com"}), allow_full=True)
    polls = 0
    worker_up = False
    up_before_healthy: bool | None = None

    def row(service: str, health: str, container_id: str) -> str:
        return json.dumps(
            {
                "Service": service,
                "State": "running",
                "Health": health,
                "ExitCode": 0,
                "ID": container_id,
                "Name": f"p-{service}-1",
            }
        )

    async def fake_run_docker(
        self: object,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        extra_env: object = None,
        registry_auth: object = None,
    ) -> tuple[int, str, str]:
        nonlocal polls, worker_up, up_before_healthy
        if args[0] == "compose" and "ps" in args:
            polls += 1
            rows = [row("egress-worker", "healthy" if polls >= 3 else "starting", "s1")]
            if worker_up:
                rows.append(row("worker", "", "w1"))
            return 0, "\n".join(rows) + "\n", ""
        if args[0] == "compose" and "up" in args:
            if args[-1] == "egress-worker":
                return 0, "", ""  # the sidecar is created first; ps already reports it starting
            assert args[-1] == "worker", args
            up_before_healthy = polls < 3
            worker_up = True
            return 0, "", ""
        if args[:1] == ["inspect"]:
            return 0, "sha256:w\n", ""
        raise AssertionError(f"unexpected docker call {list(args)}")

    monkeypatch.setattr(DockerConnection, "run", fake_run_docker)
    monkeypatch.setattr(docker_module, "_READINESS_POLL_INTERVAL_S", 0.001)
    environment = DockerEnvironment(
        project="p",
        project_dir=tmp_path,
        tree_dir=tmp_path / "tree",
        generated_file=tmp_path / "compose.generated.yaml",
        spec=spec,
        admitted=admit(spec, policy),
        may_exit=frozenset(),
        proxy_placement_mode="in_container",
        listener_port=8971,
        start_timeout_s=5.0,
        connection=DockerConnection(),
    )
    await environment.start_service("worker")
    assert polls >= 3 and up_before_healthy is False
    assert "worker" in environment.services


@pytest.mark.anyio
async def test_deadline_during_the_workload_up_still_names_the_service(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """After the sidecar is awaited, the workload's `up -d` itself can run into the deadline
    (it blocks on `depends_on`); the error must still name the service being started."""
    alpine = "alpine@sha256:" + "ab" * 32
    spec = compose_spec(
        f"services:\n  worker:\n    image: {alpine}\n    profiles: [later]\n"
        "    x-egress: {allow: [example.com]}\n"
    )
    policy = ProviderPolicy(egress_ceiling=frozenset({"example.com"}))

    async def fake_run_docker(
        self: object,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        extra_env: object = None,
        registry_auth: object = None,
    ) -> tuple[int, str, str]:
        if args[0] == "compose" and "ps" in args:
            row = {
                "Service": "egress-worker",
                "State": "running",
                "Health": "healthy",
                "ExitCode": 0,
                "ID": "s1",
                "Name": "p-egress-worker-1",
            }
            return 0, json.dumps(row) + "\n", ""
        if args[0] == "compose" and "up" in args:
            if args[-1] == "egress-worker":
                return 0, "", ""
            await anyio.sleep_forever()  # the workload `up` never returns
        raise AssertionError(f"unexpected docker call {list(args)}")

    monkeypatch.setattr(DockerConnection, "run", fake_run_docker)
    environment = DockerEnvironment(
        project="p",
        project_dir=tmp_path,
        tree_dir=tmp_path / "tree",
        generated_file=tmp_path / "compose.generated.yaml",
        spec=spec,
        admitted=admit(spec, policy),
        may_exit=frozenset(),
        proxy_placement_mode="in_container",
        listener_port=8971,
        start_timeout_s=0.2,
        connection=DockerConnection(),
    )
    with pytest.raises(ServiceStartError) as excinfo:
        await environment.start_service("worker")
    assert excinfo.value.service == "worker"
    assert "still waiting on 'worker'" in str(excinfo.value)


@pytest.mark.anyio
async def test_deadline_while_creating_a_sidecar_after_a_deferred_dependency_names_the_service(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`start_service("worker")` first starts the deferred `dep`, whose readiness wait leaves
    nothing pending; the deadline then passes while the worker's sidecar is being created (its
    `up` never returns here). The error must name the worker, not nothing."""
    alpine = "alpine@sha256:" + "ab" * 32
    spec = compose_spec(
        f"services:\n  dep:\n    image: {alpine}\n    profiles: [later]\n    network_mode: none\n"
        f"  worker:\n    image: {alpine}\n    profiles: [later]\n"
        "    x-egress: {allow: [example.com]}\n"
        "    depends_on:\n      dep: {condition: service_started}\n"
    )
    policy = ProviderPolicy(egress_ceiling=frozenset({"example.com"}))
    dep_up = False

    async def fake_run_docker(
        self: object,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        extra_env: object = None,
        registry_auth: object = None,
    ) -> tuple[int, str, str]:
        nonlocal dep_up
        if args[0] == "compose" and "ps" in args:
            rows: list[str] = []
            if dep_up:
                row = {
                    "Service": "dep",
                    "State": "running",
                    "Health": "",
                    "ExitCode": 0,
                    "ID": "d1",
                    "Name": "p-dep-1",
                }
                rows.append(json.dumps(row))
            return 0, "\n".join(rows) + "\n", ""
        if args[0] == "compose" and "up" in args:
            if args[-1] == "dep":
                dep_up = True
                return 0, "", ""
            assert args[-1] == "egress-worker", args
            await anyio.sleep_forever()  # creating the sidecar never returns
        if args[:1] == ["inspect"]:
            return 0, "sha256:d\n", ""
        raise AssertionError(f"unexpected docker call {list(args)}")

    monkeypatch.setattr(DockerConnection, "run", fake_run_docker)
    monkeypatch.setattr(docker_module, "_READINESS_POLL_INTERVAL_S", 0.001)
    environment = DockerEnvironment(
        project="p",
        project_dir=tmp_path,
        tree_dir=tmp_path / "tree",
        generated_file=tmp_path / "compose.generated.yaml",
        spec=spec,
        admitted=admit(spec, policy),
        may_exit=frozenset(),
        proxy_placement_mode="in_container",
        listener_port=8971,
        start_timeout_s=0.3,
        connection=DockerConnection(),
    )
    with pytest.raises(ServiceStartError) as excinfo:
        await environment.start_service("worker")
    assert excinfo.value.service == "worker"
    assert "still waiting on 'worker'" in str(excinfo.value)
    assert "dep" in environment.services, "the dependency had started"


@pytest.mark.anyio
async def test_teardown_runs_every_step_past_a_timed_out_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []

    async def fake_run_docker(
        self: object,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        extra_env: object = None,
        registry_auth: object = None,
    ) -> tuple[int, str, str]:
        calls.append(list(args))
        if args[0] == "compose" and "down" in args:
            raise TimeoutError
        if args[:2] == ["ps", "-aq"]:
            return 0, "c1\nc2\n", ""
        if args[:3] == ["network", "ls", "-q"]:
            return 0, "p_egress-a\n", ""
        if args[:3] == ["volume", "ls", "-q"]:
            return 0, "p_data\n", ""
        if args[:2] == ["rm", "--force"] and args[2] == "c1":
            return 1, "", "daemon busy"
        return 0, "", ""

    monkeypatch.setattr(DockerConnection, "run", fake_run_docker)
    generated = tmp_path / "compose.generated.yaml"
    generated.write_text("services: {}\n")
    spec = compose_spec(
        "services:\n  a:\n    image: alpine@sha256:" + "ab" * 32 + "\n    x-egress: full\n"
    )
    environment = DockerEnvironment(
        project="p",
        project_dir=tmp_path,
        tree_dir=tmp_path / "tree",
        generated_file=generated,
        spec=spec,
        admitted=admit(spec, ProviderPolicy(allow_full=True)),
        may_exit=frozenset(),
        proxy_placement_mode="in_container",
        listener_port=8971,
        start_timeout_s=1.0,
        connection=DockerConnection(),
        _networks=["p-net"],
    )
    with pytest.raises(ContainerError, match="docker compose down timed out"):
        await environment.stop()
    # One container's removal failed; the other container, compose's own network and volume
    # sweep, and the pre-created network were still handled.
    assert ["rm", "--force", "c1"] in calls and ["rm", "--force", "c2"] in calls
    assert ["network", "rm", "p_egress-a"] in calls
    assert ["volume", "rm", "--force", "p_data"] in calls
    assert ["network", "rm", "p-net"] in calls
    # And the environment is still stoppable, so a caller can retry the teardown.
    calls.clear()
    with pytest.raises(ContainerError):
        await environment.stop()
    assert ["rm", "--force", "c2"] in calls


def _prepared_alpine() -> PreparedEnvironment:
    spec = compose_spec(
        "services:\n  a:\n    image: alpine@sha256:" + "ab" * 32 + "\n    network_mode: none\n"
    )
    return PreparedEnvironment(
        spec=spec,
        admitted=admit(spec, ProviderPolicy()),
        platform="linux/amd64",
        images={"a": "alpine@sha256:" + "ab" * 32},
    )


def _scripted_daemon(monkeypatch: pytest.MonkeyPatch, calls: list[list[str]]) -> DockerConnection:
    async def fake_run_docker(
        self: object,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        extra_env: object = None,
        registry_auth: object = None,
    ) -> tuple[int, str, str]:
        calls.append(list(args))
        return 0, "", ""

    async def no_check(connection: object) -> None:
        return None

    monkeypatch.setattr(DockerConnection, "run", fake_run_docker)
    monkeypatch.setattr(docker_module, "_ensure_requirements", no_check)
    connection = DockerConnection()
    connection.platform = "linux/amd64"
    return connection


@pytest.mark.anyio
@pytest.mark.parametrize("remote_teardown", [True, False])
async def test_the_local_workspace_is_removed_whatever_happens_on_the_daemon(
    monkeypatch: pytest.MonkeyPatch, remote_teardown: bool
) -> None:
    calls: list[list[str]] = []
    connection = _scripted_daemon(monkeypatch, calls)

    async def started(self: DockerEnvironment) -> None:
        return None

    monkeypatch.setattr(DockerEnvironment, "_start_all", started)
    provider = DockerProvider(connection=connection)
    async with provider.environment(
        _prepared_alpine(), remote_teardown=remote_teardown
    ) as environment:
        workspace = environment.project_dir
        assert environment.generated_file.exists()
    assert not workspace.exists()
    downs = [c for c in calls if c[0] == "compose" and "down" in c]
    assert bool(downs) == remote_teardown


@pytest.mark.anyio
@pytest.mark.parametrize("remote_teardown", [True, False])
async def test_a_failed_start_removes_its_local_workspace(
    monkeypatch: pytest.MonkeyPatch, remote_teardown: bool
) -> None:
    calls: list[list[str]] = []
    connection = _scripted_daemon(monkeypatch, calls)
    workspaces: list[Path] = []

    async def fails(self: DockerEnvironment) -> None:
        workspaces.append(self.project_dir)
        raise ServiceStartError("a", "exited during startup")

    monkeypatch.setattr(DockerEnvironment, "_start_all", fails)
    provider = DockerProvider(connection=connection)
    with pytest.raises(ServiceStartError):
        async with provider.environment(_prepared_alpine(), remote_teardown=remote_teardown):
            raise AssertionError("the block must not run")
    assert workspaces and not workspaces[0].exists()
    downs = [c for c in calls if c[0] == "compose" and "down" in c]
    assert bool(downs) == remote_teardown


@pytest.mark.anyio
async def test_the_local_workspace_is_removed_even_when_remote_teardown_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    connection = _scripted_daemon(monkeypatch, calls)

    async def started(self: DockerEnvironment) -> None:
        return None

    async def broken_stop(self: DockerEnvironment) -> None:
        raise ContainerError("daemon unreachable")

    monkeypatch.setattr(DockerEnvironment, "_start_all", started)
    monkeypatch.setattr(DockerEnvironment, "stop", broken_stop)
    workspaces: list[Path] = []
    with pytest.raises(ContainerError, match="unreachable"):
        async with DockerProvider(connection=connection).environment(
            _prepared_alpine()
        ) as environment:
            workspaces.append(environment.project_dir)
    assert workspaces and not workspaces[0].exists()
