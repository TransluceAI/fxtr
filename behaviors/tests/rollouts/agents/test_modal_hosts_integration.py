"""The host layer on real Modal VM sandboxes (opt in: `pytest -m modal_integration`).

Needs a Modal token (`MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`, or the Modal configuration file)
and the local `docker` CLI. Each test creates and terminates its own sandboxes in the
`behaviors-docker-hosts` app; the first run in a workspace also builds the host image there,
which takes several minutes.
"""

import time
import uuid
from datetime import UTC, datetime

import anyio
import anyio.to_thread
import pytest

from behaviors.rollouts.agents.containers import EnvironmentSpec
from behaviors.rollouts.agents.hosts import (
    HostedDockerProvider,
    HostExpired,
    HostImage,
    HostNetwork,
    HostRequest,
    HostStopped,
    InMemorySnapshotIndex,
    NetworkGap,
    SnapshotImages,
    SnapshotRecord,
    StopReason,
)
from behaviors.rollouts.agents.modal_vm.hosts import TAG_OWNER, ModalHosts, ModalSnapshotIndex

pytestmark = [pytest.mark.anyio, pytest.mark.modal_integration]

ALPINE = "alpine@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc"
COMPOSE = f"""
services:
  agent:
    build: {{context: ./agent}}
    command: ["sleep", "infinity"]
    networks: [net]
    cpus: 1
    mem_limit: 1g
  peer:
    image: {ALPINE}
    command: ["sh", "-c", "while true; do echo pong | nc -l -p 7000; done"]
    networks: [net]
    cpus: 1
    mem_limit: 1g
networks:
  net: {{internal: true}}
"""
DOCKERFILE = f"FROM {ALPINE}\nRUN echo built-on-the-build-host > /marker\n"


def _terminate_owned_by(hosts: ModalHosts, owner: str) -> str:
    """Terminate the one running host `owner` has, from outside its block; returns its id."""
    import modal

    app = modal.App.lookup(hosts.vms.app_name)
    (sandbox,) = modal.Sandbox.list(app_id=app.app_id, tags={TAG_OWNER: owner})
    sandbox.terminate()
    return sandbox.object_id


def _small(
    lifetime_s: float, network: HostNetwork, driver_timeout_s: float | None = 300.0
) -> HostRequest:
    return HostRequest(
        cpus=1,
        memory_mb=2048,
        disk_gb=50,
        lifetime_s=lifetime_s,
        network=network,
        driver_timeout_s=driver_timeout_s,
    )


# Whether each of two public addresses accepts a TCP connection from the host.
PROBE = [
    "bash",
    "-c",
    'for a in 1.1.1.1 8.8.8.8; do timeout 5 bash -c "exec 3<>/dev/tcp/$a/443" 2>/dev/null'
    " && echo open-$a || echo blocked-$a; done",
]


async def test_an_environment_is_built_once_and_runs_from_a_snapshot_with_no_network() -> None:
    """Built once on an open build VM; then two environments, each on its own VM booted from the
    snapshot with its network blocked, the second prepared by another provider sharing the
    snapshot index, as a second driver would."""
    spec = EnvironmentSpec(
        {"compose.yaml": COMPOSE.encode(), "agent/Dockerfile": DOCKERFILE.encode()}
    )
    hosts = ModalHosts()
    build = HostRequest(
        cpus=2, memory_mb=4096, disk_gb=100, lifetime_s=1800.0, network=HostNetwork.open()
    )
    index = InMemorySnapshotIndex()

    def provider() -> HostedDockerProvider:
        images = SnapshotImages(hosts, build=build, index=index)
        return HostedDockerProvider(hosts, images, cpus=2, memory_mb=4096, lifetime_s=1800.0)

    prepared = await provider().prepare(spec)
    for run in range(2):
        started = time.monotonic()
        again = provider()
        assert await again.prepare(spec) == prepared
        assert time.monotonic() - started < 5.0, "a later prepare builds nothing"
        async with again.environment(prepared) as environment:
            agent = environment.services["agent"]
            marker = await agent.exec(["cat", "/marker"])
            assert marker.stdout == "built-on-the-build-host\n", f"run {run}: the built image"
            reach = await agent.exec(
                [
                    "sh",
                    "-c",
                    # TCP, not ping: under userns-remap a container without NET_RAW can't ping.
                    "for i in 1 2 3 4 5; do"
                    ' [ "$(nc -w 3 peer 7000 </dev/null)" = pong ] && echo peer && break;'
                    " sleep 1; done;"
                    " wget -q -T 3 -O- http://1.1.1.1 >/dev/null 2>&1 && echo internet"
                    " || echo cut-off",
                ]
            )
            assert reach.stdout.split() == ["peer", "cut-off"]
            stream = await agent.open_stream(["sh", "-c", "read line; echo got:$line"])
            await stream.send(b"hello\n")
            assert await stream.receive() == b"got:hello\n"
            await stream.aclose()


async def test_snapshot_records_are_shared_through_a_modal_dict() -> None:
    key = uuid.uuid4().hex
    record = SnapshotRecord(HostImage("modal", "im-test", datetime(2030, 1, 1, tzinfo=UTC)), {})
    index = ModalSnapshotIndex(name="behaviors-docker-host-snapshots-test")
    assert await index.get(key) is None
    await index.put(key, record)
    assert await ModalSnapshotIndex(name="behaviors-docker-host-snapshots-test").get(key) == record


async def test_an_open_host_reaches_out_and_its_stop_is_reported() -> None:
    hosts = ModalHosts()
    async with hosts.host(_small(600.0, HostNetwork.open())) as host:
        assert await hosts.stop(host.id) is None
        assert (await host.run(PROBE)).stdout.split() == ["open-1.1.1.1", "open-8.8.8.8"]
        security = await host.run(["docker", "info", "--format", "{{json .SecurityOptions}}"])
        assert "name=userns" in security.stdout, "the daemon runs with userns-remap"
        echoed = await host.run(["sh", "-c", "cat; exit 3"], input=b"secret")
        assert (echoed.stdout, echoed.exit_code) == ("secret", 3)
        host_id = host.id
    await anyio.sleep(3)
    stop = await hosts.stop(host_id)
    assert stop is not None and stop.reason is StopReason.RELEASED


# What the host itself reaches, as `curl` sees it: the HTTP status of each request, or 000 when
# no connection carried one. `-k` only where the address is asked for by number.
_REACHES = """
status() { curl -s -m 15 -o /dev/null -w '%{http_code}' "$@" || true; echo; }
echo "listed-name $(status https://pypi.org/simple/pip/)"
echo "other-name $(status https://example.com/)"
echo "same-cdn-other-name $(status https://files.pythonhosted.org/)"
echo "listed-name-plain-http $(status http://pypi.org/simple/pip/)"
echo "listed-address $(status -k https://1.1.1.1/)"
echo "other-address $(status -k https://1.0.0.1/)"
echo "listed-name-aimed-elsewhere $(status --resolve pypi.org:443:1.0.0.1 https://pypi.org/simple/pip/)"
echo "under-wildcard $(status https://www.python.org/)"
echo "wildcard-domain-itself $(status https://python.org/)"
"""


async def test_an_allowlisted_host_reaches_only_what_its_allowlist_names() -> None:
    """The network a host gets for its environment's egress grants, from the host itself (a
    process outside every container, as one that escaped would be): the listed names over HTTPS
    and the listed address, and no other name or address. A connection that names a listed host
    while aimed at another address arrives at the listed host. The request accepts the gaps of
    Modal's matching by name, and the one checked here is that a wildcard takes in the domain
    itself; if that assertion fails, Modal has closed the gap and its declaration can go."""
    hosts = ModalHosts()
    network = HostNetwork.only(
        "1.1.1.1/32",
        domains=("pypi.org", "*.python.org"),
        tolerate=frozenset(
            {NetworkGap.PROVIDER_DNS, NetworkGap.DOMAIN_FRONTING, NetworkGap.WILDCARD_APEX}
        ),
    )
    async with hosts.host(_small(600.0, network)) as host:
        probed = await host.run(["bash", "-c", _REACHES], timeout_s=180.0)
    reached = dict(line.split() for line in probed.stdout.splitlines())
    assert reached["listed-name"] == "200", probed.stderr
    assert reached["listed-address"] != "000", "an address is reachable on any port"
    assert reached["listed-name-aimed-elsewhere"] == "200", "connected by name, certificate valid"
    assert reached["under-wildcard"] == "200"
    assert reached["wildcard-domain-itself"] != "000", "the declared gap: WILDCARD_APEX"
    assert (
        reached["other-name"],
        reached["same-cdn-other-name"],
        reached["other-address"],
        reached["listed-name-plain-http"],
    ) == ("000", "000", "000", "000"), "only TLS to a listed name, or a listed address"


async def test_a_blocked_host_has_no_network_and_expires_before_its_deadline() -> None:
    hosts = ModalHosts()
    started = time.monotonic()
    with pytest.raises(HostExpired):
        async with hosts.host(_small(90.0, HostNetwork.blocked())) as host:
            assert (await host.run(PROBE)).stdout.split() == ["blocked-1.1.1.1", "blocked-8.8.8.8"]
            await anyio.sleep(300)
    assert time.monotonic() - started < 90.0, "cancelled before Modal's own timeout"


async def test_a_host_ends_itself_when_it_stops_hearing_from_its_driver() -> None:
    """Heartbeats keep a host up past its driver timeout; when they stop (here the driver's event
    loop is blocked, as a killed driver's would be gone), the host ends long before its
    lifetime."""
    hosts = ModalHosts()
    async with hosts.host(_small(900.0, HostNetwork.blocked(), driver_timeout_s=20.0)) as host:
        await anyio.sleep(50)
        assert await hosts.stop(host.id) is None, "two timeouts on, the driver is still heard"
        time.sleep(40)  # nothing is sent while the event loop is blocked
        with anyio.fail_after(60):
            while (stop := await hosts.stop(host.id)) is None:
                await anyio.sleep(2)
    assert stop.reason is StopReason.GUEST_EXIT, stop


async def test_a_host_terminated_under_an_environment_is_reported_with_its_reason() -> None:
    spec = EnvironmentSpec(
        {"compose.yaml": COMPOSE.encode(), "agent/Dockerfile": DOCKERFILE.encode()}
    )
    owner = f"integration-{uuid.uuid4().hex[:8]}"
    hosts = ModalHosts()
    build = HostRequest(
        cpus=2, memory_mb=4096, disk_gb=100, lifetime_s=1800.0, network=HostNetwork.open()
    )
    provider = HostedDockerProvider(
        hosts,
        SnapshotImages(hosts, build=build),
        cpus=2,
        memory_mb=4096,
        lifetime_s=1800.0,
        owner=owner,
    )
    prepared = await provider.prepare(spec)
    host_id = ""
    with pytest.raises(HostStopped) as caught:
        async with provider.environment(prepared) as environment:
            host_id = await anyio.to_thread.run_sync(_terminate_owned_by, hosts, owner)
            with anyio.fail_after(300):
                while True:
                    await environment.services["agent"].exec(["true"])
                    await anyio.sleep(2)
    assert caught.value.host_id == host_id
    assert caught.value.stop.reason is StopReason.RELEASED, caught.value.stop
