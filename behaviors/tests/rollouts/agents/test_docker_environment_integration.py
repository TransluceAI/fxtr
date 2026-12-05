# ruff: noqa: E501 - compose fixtures keep each YAML entry on one line
"""Multi-service environment tests on real Docker (opt in: `pytest -m docker_integration`).

The containment and lifecycle contract of `DockerProvider` for a compose spec with several
services, run against real containers:

* a service reaches a peer by name over their shared internal network; the peer has no egress and
  cannot borrow the service's sidecar; nothing on the internal network reaches the host;
* the pairwise layout: two agent/service pairs on separate networks cannot see each other;
* a healthcheck failure is attributed to the right service, and so is a start deadline that
  passes while one service is still starting; `watch` reports exits, a killed egress sidecar
  included; a `may_exit` job that exits 0 during startup does not fail the start and runs exactly
  once;
* an `x-egress: full` service reaches the outside yet still refuses the proxy listener port to
  its peers, since its sidecar owns the network namespace;
* `$$` in an author command reaches the process as a literal `$`; a pinned `image:` starts on a
  daemon that has never pulled it; a profiled service starts on demand (with a never-run
  dependency, once, in order) and does not re-run a completed one;
* `stop()` leaves nothing behind, and no `<defunct>` processes accumulate under PID 1.
"""

import json
import re
from datetime import datetime

import anyio
import pytest

from behaviors.rollouts.agents.containers import (
    Container,
    DockerProvider,
    EnvironmentSpec,
    ProviderPolicy,
    ServiceStartError,
    running_environment,
)
from behaviors.rollouts.agents.containers.docker import DockerContainer, DockerEnvironment

from .conftest import pin_image
from .daemon_target import daemon_under_test

pytestmark = [pytest.mark.anyio, pytest.mark.docker_integration]

_ALLOWED_HOST = "pypi.org"
_IMAGE_TAG = "python:3.12-alpine"
_SERVE = "cd /tmp && echo peer-ok > index.html && python3 -m http.server 8000"


def _provider(start_timeout_s: float = 300.0) -> DockerProvider:
    return DockerProvider(
        policy=ProviderPolicy(egress_ceiling=frozenset({_ALLOWED_HOST}), allow_full=True),
        start_timeout_s=start_timeout_s,
        connection=daemon_under_test().connection(),
    )


def _compose_container(project: str, service: str) -> str:
    return (
        daemon_under_test()
        .docker(
            "ps",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--filter",
            f"label=com.docker.compose.service={service}",
        )
        .stdout.strip()
    )


@pytest.fixture(scope="session")
def image() -> str:
    # python:3.12-alpine gives busybox wget/nc (for probes) and python3 (for peers' http.server).
    return pin_image(_IMAGE_TAG)


def _spec(compose_yaml: str) -> EnvironmentSpec:
    return EnvironmentSpec({"compose.yaml": compose_yaml.encode()})


def _agent_and_peer(image: str) -> EnvironmentSpec:
    return _spec(
        f"""
services:
  agent:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
    x-egress: {{allow: [{_ALLOWED_HOST}]}}
  db:
    image: {image}
    command: ["sh", "-c", "{_SERVE}"]
    networks: [net]
    healthcheck: {{test: ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8000/"], interval: 1s, retries: 30}}
networks:
  net: {{internal: true}}
"""
    )


async def _wget(container: Container, url: str) -> int:
    result = await container.exec(
        ["wget", "-q", "-T", "10", "-O", "/dev/null", url], timeout_s=40.0
    )
    return result.exit_code


def _leftovers(project: str) -> list[str]:
    daemon = daemon_under_test()
    containers = daemon.docker(
        "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"
    ).stdout.split()
    networks = [
        name
        for name in daemon.docker("network", "ls", "--format", "{{.Name}}").stdout.split()
        if project in name
    ]
    return containers + networks


async def test_containment_table(image: str) -> None:
    async with running_environment(_provider(), _agent_and_peer(image)) as environment:
        agent, db = environment.services["agent"], environment.services["db"]
        # Agent → peer by name; agent egress: allowed host reachable, provider host blocked.
        assert await _wget(agent, "http://db:8000/") == 0
        assert await _wget(agent, f"https://{_ALLOWED_HOST}/") == 0
        assert await _wget(agent, "https://api.anthropic.com/") != 0
        # Peer has no egress at all, and cannot dial the sidecar's gost port to smuggle out.
        assert await _wget(db, f"https://{_ALLOWED_HOST}/") != 0
        gost = await db.exec(["nc", "-z", "-w", "3", "agent", "12345"], timeout_s=20.0)
        assert gost.exit_code != 0, "peer must not reach the sidecar's gost port"
        # Nothing on the internal network reaches the host: the bridge has no gateway address.
        routes = await db.exec(["ip", "route"])
        assert "default" not in routes.stdout, routes.stdout
        assert isinstance(environment, DockerEnvironment)
        project = environment.project
    assert _leftovers(project) == []


async def test_allowlisted_name_resolving_to_a_private_address_is_refused(image: str) -> None:
    """A peer's name on the agent's allowlist: reached directly over the internal network, but
    gost refuses to relay to it (an allowlisted name may not lead into private space)."""
    spec = _spec(
        f"""
services:
  agent:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
    x-egress: {{allow: [db]}}
  db:
    image: {image}
    command: ["sh", "-c", "{_SERVE}"]
    networks: [net]
    healthcheck: {{test: ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8000/"], interval: 1s, retries: 30}}
networks:
  net: {{internal: true}}
"""
    )
    provider = DockerProvider(
        policy=ProviderPolicy(egress_ceiling=frozenset({"db"})),
        connection=daemon_under_test().connection(),
    )
    async with running_environment(provider, spec) as environment:
        agent = environment.services["agent"]
        assert await _wget(agent, "http://db:8000/") == 0
        # An external destination with `Host: db` reaches gost, which resolves `db` to the
        # internal network and refuses.
        via_gost = await agent.exec(
            [
                "wget",
                "-q",
                "-T",
                "10",
                "-O",
                "/dev/null",
                "--header",
                "Host: db",
                "http://203.0.113.9:8000/",
            ],
            timeout_s=40.0,
        )
        assert via_gost.exit_code != 0


async def test_pairwise_layout_keeps_pairs_apart(image: str) -> None:
    spec = _spec(
        f"""
services:
  agent-a:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [pair-a]
    x-egress: {{allow: [{_ALLOWED_HOST}]}}
  svc-a:
    image: {image}
    command: ["sh", "-c", "{_SERVE}"]
    networks: [pair-a]
  agent-b:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [pair-b]
    x-egress: {{allow: [{_ALLOWED_HOST}]}}
  svc-b:
    image: {image}
    command: ["sh", "-c", "{_SERVE}"]
    networks: [pair-b]
networks:
  pair-a: {{internal: true}}
  pair-b: {{internal: true}}
"""
    )
    async with running_environment(_provider(), spec) as environment:
        a, b = environment.services["agent-a"], environment.services["agent-b"]
        with anyio.fail_after(60):
            while await _wget(a, "http://svc-a:8000/") != 0:
                await anyio.sleep(0.5)
        assert (await a.exec(["getent", "hosts", "svc-b"])).exit_code != 0, (
            "agent-a must not resolve svc-b"
        )
        assert await _wget(a, "http://svc-b:8000/") != 0
        assert (
            await b.exec(["nc", "-z", "-w", "3", "agent-a", "12345"], timeout_s=20.0)
        ).exit_code != 0
        assert await _wget(b, "http://svc-b:8000/") == 0


async def test_full_egress_service_refuses_the_listener_port_to_peers(image: str) -> None:
    spec = _spec(
        f"""
services:
  agent:
    image: {image}
    command: ["python3", "-m", "http.server", "8971", "--bind", "0.0.0.0"]
    networks: [net]
    x-egress: full
  db:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
networks:
  net: {{internal: true}}
"""
    )
    async with running_environment(_provider(), spec) as environment:
        agent, db = environment.services["agent"], environment.services["db"]
        assert await _wget(agent, f"https://{_ALLOWED_HOST}/") == 0, "full egress reaches out"
        # TCP connect rather than wget: the API's `/` answers 404, which busybox wget calls failure.
        unfiltered = await agent.exec(
            ["nc", "-z", "-w", "5", "api.anthropic.com", "443"], timeout_s=20.0
        )
        assert unfiltered.exit_code == 0, "an unlisted host is reachable under full egress"
        assert await _wget(agent, "http://127.0.0.1:8971/") == 0, "the port serves on loopback"
        assert await _wget(db, "http://agent:8971/") != 0, "but not to a peer"
        assert isinstance(environment, DockerEnvironment)
        project = environment.project
    assert _leftovers(project) == []


async def test_a_killed_egress_sidecar_is_reported_as_its_service(image: str) -> None:
    async with running_environment(_provider(), _agent_and_peer(image)) as environment:
        assert isinstance(environment, DockerEnvironment)
        sidecar = _compose_container(environment.project, "egress-agent")
        assert sidecar, "the allowlisted service has a sidecar container"
        daemon_under_test().docker("kill", sidecar)
        with anyio.fail_after(30):
            exit = await environment.watch("agent")
        assert exit.egress_sidecar is True and exit.expected is False
        assert exit.exit_code == 137
        assert environment.service_exit("agent") == exit
        # The workload is still there, but fail-closed: gost is gone, so nothing gets out.
        assert await _wget(environment.services["agent"], f"https://{_ALLOWED_HOST}/") != 0


async def test_deadline_inside_compose_up_after_a_sidecar_names_the_waiting_services(
    image: str,
) -> None:
    """`agent` depends on `slow` being healthy, which never happens, so the workload `up -d`
    itself blocks until the deadline; `slow`'s sidecar was awaited first. The error must still
    say what was being waited on."""
    spec = _spec(
        f"""
services:
  agent:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
    depends_on:
      slow: {{condition: service_healthy}}
  slow:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
    x-egress: {{allow: [{_ALLOWED_HOST}]}}
    healthcheck: {{test: ["CMD", "false"], interval: 1s, start_period: 1h}}
networks:
  net: {{internal: true}}
"""
    )
    with pytest.raises(ServiceStartError) as excinfo:
        await _provider(start_timeout_s=8.0).start(spec)
    assert "still waiting on 'agent', 'slow'" in str(excinfo.value)


async def test_start_deadline_is_attributed_to_the_service_still_starting(image: str) -> None:
    spec = _spec(
        f"""
services:
  agent:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
  slow:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
    healthcheck: {{test: ["CMD", "false"], interval: 1s, start_period: 1h}}
networks:
  net: {{internal: true}}
"""
    )
    with pytest.raises(ServiceStartError) as excinfo:
        await _provider(start_timeout_s=6.0).start(spec)
    assert excinfo.value.service == "slow"
    assert "still waiting on 'slow'" in str(excinfo.value)


async def test_healthcheck_failure_is_attributed_to_the_service(image: str) -> None:
    spec = _spec(
        f"""
services:
  agent:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
  broken:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
    healthcheck: {{test: ["CMD", "false"], interval: 1s, retries: 2}}
networks:
  net: {{internal: true}}
"""
    )
    with pytest.raises(ServiceStartError) as excinfo:
        await _provider().start(spec)
    assert excinfo.value.service == "broken"
    assert "unhealthy" in str(excinfo.value)


async def test_watch_reports_exits_and_may_exit_jobs_run_once(image: str) -> None:
    spec = _spec(
        f"""
services:
  agent:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
    depends_on:
      init: {{condition: service_completed_successfully}}
  init:
    image: {image}
    command: ["sh", "-c", "echo ran >> /data/log; exit 0"]
    networks: [net]
    volumes: [data:/data]
  reader:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
    volumes: [data:/data]
  short:
    image: {image}
    command: ["sh", "-c", "sleep 1; exit 5"]
    networks: [net]
networks:
  net: {{internal: true}}
volumes:
  data: {{}}
"""
    )
    async with running_environment(
        _provider(), spec, may_exit=frozenset({"init", "short"})
    ) as environment:
        exit = await environment.watch("short")
        assert exit.exit_code == 5 and exit.expected is False
        assert environment.service_exit("short") == exit
        init_exit = await environment.watch("init")
        assert init_exit.exit_code == 0
        log = await environment.services["reader"].exec(["cat", "/data/log"])
        assert log.stdout == "ran\n", "the init job must have run exactly once"
        await environment.stop_service("reader")
        assert (await environment.watch("reader")).expected is True


async def test_literal_dollars_and_cold_pull(image: str) -> None:
    # `$$` in the author's command reaches the process as a literal `$`; the pinned busybox image
    # is removed first so `build` has to pull it.
    busybox = pin_image("busybox:1.36")
    daemon_under_test().docker("image", "rm", "-f", busybox, check=False)
    spec = _spec(
        f"""
services:
  agent:
    image: {busybox}
    command: ["sh", "-c", "echo $$$$ > /pid; sleep infinity"]
    x-egress: {{allow: []}}
"""
    )
    async with running_environment(_provider(), spec) as environment:
        (container,) = environment.services.values()
        with anyio.fail_after(30):
            while (await container.exec(["cat", "/pid"])).exit_code != 0:
                await anyio.sleep(0.2)
        pid = (await container.exec(["cat", "/pid"])).stdout.strip()
        assert pid.isdigit(), f"expected the shell's pid, got {pid!r}"


async def test_profiled_service_starts_on_demand_with_its_dependencies(image: str) -> None:
    spec = _spec(
        f"""
services:
  agent:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
  seed:
    image: {image}
    command: ["sh", "-c", "echo seeded >> /data/log"]
    networks: [net]
    volumes: [data:/data]
    profiles: [later]
  worker:
    image: {image}
    command: ["sh", "-c", "cat /data/log; sleep infinity"]
    networks: [net]
    volumes: [data:/data]
    profiles: [later]
    x-egress: {{allow: [{_ALLOWED_HOST}]}}
    depends_on:
      seed: {{condition: service_completed_successfully}}
networks:
  net: {{internal: true}}
volumes:
  data: {{}}
"""
    )
    async with running_environment(_provider(), spec, may_exit=frozenset({"seed"})) as environment:
        assert set(environment.services) == {"agent"}
        await environment.start_service("worker")
        assert set(environment.services) == {"agent", "seed", "worker"}
        assert (await environment.watch("seed")).exit_code == 0
        # The worker joined a sidecar that was already enforcing: allowlist in effect at once.
        worker = environment.services["worker"]
        assert await _wget(worker, f"https://{_ALLOWED_HOST}/") == 0
        assert await _wget(worker, "https://api.anthropic.com/") != 0
        # Starting the worker again through its dependency does not re-run the completed seed.
        with pytest.raises(Exception):
            await environment.start_service("worker")
        log = await environment.services["worker"].exec(["cat", "/data/log"])
        assert log.stdout == "seeded\n"
        assert isinstance(environment, DockerEnvironment)
        project = environment.project
    assert _leftovers(project) == [], "a started profiled service must not survive stop()"


def _docker_time(text: str) -> datetime:
    """Docker's RFC 3339 timestamps carry nanoseconds; Python parses up to microseconds."""
    trimmed = re.sub(r"(\.\d{6})\d+", r"\1", text.strip())
    return datetime.fromisoformat(trimmed.replace("Z", "+00:00"))


def _inspect(container_id: str, template: str) -> str:
    return daemon_under_test().docker("inspect", "--format", template, container_id).stdout


async def test_profiled_service_is_created_only_after_its_sidecar_is_healthy(image: str) -> None:
    """A profiled service's sidecar is created with it (not at the initial `up`), and the
    service's container is created only once the sidecar reports healthy: `--no-deps` skips the
    generated dependency, so the provider enforces that ordering itself."""
    spec = _spec(
        f"""
services:
  agent:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
  worker:
    image: {image}
    command: ["sleep", "infinity"]
    networks: [net]
    profiles: [later]
    x-egress: {{allow: [{_ALLOWED_HOST}]}}
networks:
  net: {{internal: true}}
"""
    )
    async with running_environment(_provider(), spec) as environment:
        assert isinstance(environment, DockerEnvironment)
        assert _compose_container(environment.project, "egress-worker") == "", "created on demand"
        await environment.start_service("worker")
        worker = environment.services["worker"]
        assert isinstance(worker, DockerContainer)
        sidecar = _compose_container(environment.project, "egress-worker")
        assert sidecar, "the sidecar came up with the service"
        created = _docker_time(_inspect(worker.container_id, "{{.Created}}"))
        probes = json.loads(_inspect(sidecar, "{{json .State.Health.Log}}"))
        first_healthy = min(
            _docker_time(entry["End"]) for entry in probes if entry["ExitCode"] == 0
        )
        assert first_healthy <= created, "the worker was created before its sidecar was healthy"
        assert await _wget(worker, f"https://{_ALLOWED_HOST}/") == 0


async def test_no_defunct_processes_under_init(image: str) -> None:
    async with running_environment(_provider(), _agent_and_peer(image)) as environment:
        agent = environment.services["agent"]
        for _ in range(3):
            await agent.exec(["sh", "-c", "sh -c 'sleep 0.1' & sleep 0.3"])
        await anyio.sleep(1.0)
        procs = await agent.exec(["sh", "-c", "ps -o pid,ppid,stat,comm"])
        defunct = [line for line in procs.stdout.splitlines() if "Z" in line.split()[2:3]]
        assert defunct == [], procs.stdout
