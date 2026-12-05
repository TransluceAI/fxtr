"""The host layer on real EC2 instances (opt in: `pytest -m ec2_integration`).

Needs an installation (`behaviors-ec2 setup` and `bake-ami`), AWS credentials that may assume its
driver role, a Region (`AWS_REGION` or the SDK's default), and the local `docker` and `ssh` CLIs.
The installation is `BEHAVIORS_EC2_STACK`, or the default stack name. Each test leases and
terminates its own instances, which are billed; the first run against an installation also builds
the environment's images on a build host.
"""

import dataclasses
import os
import time
import uuid
from typing import Any

import anyio
import boto3
import pytest

from behaviors.rollouts.agents.containers import (
    EnvironmentSpec,
    ProviderPolicy,
    UnsupportedCapabilityError,
)
from behaviors.rollouts.agents.ec2 import aws, deploy, names
from behaviors.rollouts.agents.ec2.ami import latest_host_image
from behaviors.rollouts.agents.ec2.capacity import CapacityRegistry
from behaviors.rollouts.agents.ec2.hosts import RELAY_DOMAIN_GAPS, RUNTIME_GAPS, Ec2Hosts
from behaviors.rollouts.agents.ec2.lease import StackInfo, ec2_inspector, instance_shape
from behaviors.rollouts.agents.ec2.provider import ec2_capacity, ec2_docker_provider
from behaviors.rollouts.agents.hosts import (
    HostExpired,
    HostNetwork,
    HostRequest,
    HostStop,
    HostStopped,
    StopReason,
)

pytestmark = [pytest.mark.anyio, pytest.mark.ec2_integration]

INSTANCE_TYPE = "m7i.large"
RELAY_INSTANCE_TYPE = "t3.small"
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
SPEC = EnvironmentSpec({"compose.yaml": COMPOSE.encode(), "agent/Dockerfile": DOCKERFILE.encode()})
# Whether each of two public addresses accepts a TCP connection from the host, and whether a
# public name resolves.
PROBE = [
    "bash",
    "-c",
    'for a in 1.1.1.1 8.8.8.8; do timeout 5 bash -c "exec 3<>/dev/tcp/$a/443" 2>/dev/null'
    " && echo open-$a || echo blocked-$a; done;"
    " getent hosts example.com >/dev/null && echo resolves || echo no-dns",
]


def _installation() -> deploy.Installation:
    return deploy.Installation(
        session=boto3.Session(region_name=os.environ.get("AWS_REGION")),
        stack=os.environ.get("BEHAVIORS_EC2_STACK", names.DEFAULT_STACK),
    )


async def _hosts() -> Ec2Hosts:
    installation = _installation()
    stack = StackInfo.from_outputs(installation.stack, dict(deploy.outputs(installation)))
    session = await aws.call(aws.as_driver, installation.session, stack.driver_role)
    image_id = await latest_host_image(session, stack, INSTANCE_TYPE)
    assert image_id is not None, "no published host image; run `behaviors-ec2 bake-ami`"
    instance = await instance_shape(session, INSTANCE_TYPE)
    relay = await instance_shape(session, RELAY_INSTANCE_TYPE)
    capacity = CapacityRegistry(instance.vcpus + relay.vcpus, inspector=ec2_inspector(session))
    return Ec2Hosts(session, stack, capacity, instance, image_id, relay_instance=relay)


def _request(
    lifetime_s: float, network: HostNetwork, owner: str, driver_timeout_s: float | None = 300.0
) -> HostRequest:
    return HostRequest(
        cpus=2,
        memory_mb=4096,
        disk_gb=100,
        lifetime_s=lifetime_s,
        network=network,
        owner=owner,
        driver_timeout_s=driver_timeout_s,
    )


def _owner() -> str:
    return f"integration-{uuid.uuid4().hex[:8]}"


async def _running(hosts: Ec2Hosts, owner: str) -> list[str]:
    """The installation's running instances leased for `owner`."""
    ec2 = aws.client(hosts.session, "ec2")
    filters: Any = [
        {"Name": f"tag:{names.TAG_STACK}", "Values": [hosts.stack.stack]},
        {"Name": f"tag:{names.TAG_OWNER}", "Values": [owner]},
        {"Name": "instance-state-name", "Values": ["pending", "running"]},
    ]
    found = await aws.call(ec2.describe_instances, Filters=filters)
    return [
        instance["InstanceId"]
        for reservation in found.get("Reservations", [])
        for instance in reservation.get("Instances", [])
    ]


async def _stop_of(hosts: Ec2Hosts, host_id: str, *, within_s: float = 180.0) -> HostStop:
    with anyio.fail_after(within_s):
        while True:
            stop = await hosts.stop(host_id)
            if stop is not None:
                return stop
            await anyio.sleep(3)


async def test_an_environment_is_prepared_into_ecr_and_runs_on_a_runtime_host() -> None:
    installation = _installation()
    capacity = await ec2_capacity(installation, max_vcpus=8)
    owner = _owner()
    provider = await ec2_docker_provider(
        installation, capacity=capacity, lease_duration_s=1800.0, owner=owner
    )
    prepared = await provider.prepare(SPEC)
    started = time.monotonic()
    assert await provider.prepare(SPEC) == prepared
    assert time.monotonic() - started < 60.0, "the second prepare builds nothing"
    assert set(prepared.stored) == {"agent", "peer"}
    assert all(stored.runs_as(prepared.images[n]) for n, stored in prepared.stored.items())
    hosts = provider.hosted.hosts
    assert isinstance(hosts, Ec2Hosts)
    async with provider.environment(prepared) as environment:
        assert len(await _running(hosts, owner)) == 1
        agent = environment.services["agent"]
        marker = await agent.exec(["cat", "/marker"])
        assert marker.stdout == "built-on-the-build-host\n", "the image built on the build host"
        reach = await agent.exec(
            [
                "sh",
                "-c",
                # TCP, not ping: under userns-remap a container without NET_RAW can't ping.
                "for i in 1 2 3 4 5; do"
                ' [ "$(nc -w 3 peer 7000 </dev/null)" = pong ] && echo peer && break;'
                " sleep 1; done;"
                " wget -q -T 3 -O- http://1.1.1.1 >/dev/null 2>&1 && echo internet || echo cut-off",
            ]
        )
        assert reach.stdout.split() == ["peer", "cut-off"]
        stream = await agent.open_stream(["sh", "-c", "read line; echo got:$line"])
        await stream.send(b"hello\n")
        assert await stream.receive() == b"got:hello\n"
        await stream.aclose()


async def test_a_service_granted_egress_reaches_only_its_allowlist() -> None:
    """The sidecar's image comes from ECR with the services', the host of an environment with
    egress is a runtime host with a relay leased beside it, and the service reaches the listed
    host through its sidecar and the relay, over HTTPS only (plain HTTP to it is refused, as
    on every provider), and nothing else; its peer, without egress, still reaches nothing.
    Without a relay instance type the provider refuses the spec, since nothing outside the host
    would hold it to the allowlist."""
    installation = _installation()
    capacity = await ec2_capacity(installation, max_vcpus=8)
    owner = _owner()
    policy = ProviderPolicy(egress_ceiling=frozenset({"pypi.org"}))
    provider = await ec2_docker_provider(
        installation, capacity=capacity, policy=policy, lease_duration_s=1800.0, owner=owner
    )
    assert provider.relay_instance is not None, "a relay is the default"
    compose = COMPOSE.replace(
        'command: ["sleep", "infinity"]\n',
        'command: ["sleep", "infinity"]\n    x-egress: {allow: [pypi.org]}\n',
        1,
    )
    spec = EnvironmentSpec(
        {"compose.yaml": compose.encode(), "agent/Dockerfile": DOCKERFILE.encode()}
    )
    with pytest.raises(UnsupportedCapabilityError, match="no allowlist network policy"):
        await dataclasses.replace(provider, relay_instance=None).prepare(spec)
    prepared = await provider.prepare(spec)
    assert prepared.stored_sidecar is not None
    assert prepared.stored_sidecar.runs_as(prepared.sidecar_image or "")
    fetch = "wget -q -T 15 -O /dev/null https://{}/ && echo reached || echo refused"
    async with provider.environment(prepared) as environment:
        agent, peer = environment.services["agent"], environment.services["peer"]
        listed = await agent.exec(["sh", "-c", fetch.format("pypi.org")], timeout_s=60.0)
        other = await agent.exec(["sh", "-c", fetch.format("example.com")], timeout_s=60.0)
        plain = fetch.replace("https://", "http://")
        listed_http = await agent.exec(["sh", "-c", plain.format("pypi.org")], timeout_s=60.0)
        other_http = await agent.exec(["sh", "-c", plain.format("example.com")], timeout_s=60.0)
        by_name = await agent.exec(["sh", "-c", "nc -w 3 peer 7000 </dev/null"], timeout_s=30.0)
        cut_off = await peer.exec(["sh", "-c", fetch.format("pypi.org")], timeout_s=60.0)
    assert (listed.stdout.strip(), other.stdout.strip()) == ("reached", "refused"), listed.stderr
    assert (listed_http.stdout.strip(), other_http.stdout.strip()) == ("refused", "refused"), (
        "a listed hostname is HTTPS only"
    )
    assert by_name.stdout.strip() == "pong", "peers are still reached by name"
    assert cut_off.stdout.strip() == "refused", "a service without egress has no route"


async def test_a_host_ends_itself_when_it_stops_hearing_from_its_driver() -> None:
    """Heartbeats keep a host up past its driver timeout; when they stop (here the driver's event
    loop is blocked, as a killed driver's would be gone), the host powers itself off long before
    its deadline."""
    hosts = await _hosts()
    owner = _owner()
    request = _request(1800.0, HostNetwork.open(), owner, driver_timeout_s=30.0)
    async with hosts.host(request) as host:
        await anyio.sleep(75)
        assert await hosts.stop(host.id) is None, "two timeouts on, the driver is still heard"
        time.sleep(60)  # nothing is sent while the event loop is blocked
        stop = await _stop_of(hosts, host.id)
    assert stop.reason is StopReason.GUEST_EXIT, stop


async def test_a_host_terminated_under_an_environment_is_reported_with_its_reason() -> None:
    installation = _installation()
    capacity = await ec2_capacity(installation, max_vcpus=8)
    owner = _owner()
    provider = await ec2_docker_provider(
        installation, capacity=capacity, lease_duration_s=1800.0, owner=owner
    )
    hosts = provider.hosted.hosts
    assert isinstance(hosts, Ec2Hosts)
    prepared = await provider.prepare(SPEC)
    host_id = ""
    with pytest.raises(HostStopped) as caught:
        async with provider.environment(prepared) as environment:
            (host_id,) = await _running(hosts, owner)
            ec2 = aws.client(hosts.session, "ec2")
            await aws.call(ec2.terminate_instances, InstanceIds=[host_id])
            with anyio.fail_after(600):
                while True:
                    await environment.services["agent"].exec(["true"])
                    await anyio.sleep(2)
    assert caught.value.host_id == host_id
    assert caught.value.stop.reason is StopReason.RELEASED, caught.value.stop


async def test_an_open_host_reaches_the_internet_and_its_own_shutdown_is_reported() -> None:
    hosts = await _hosts()
    owner = _owner()
    async with hosts.host(_request(1800.0, HostNetwork.open(), owner)) as host:
        assert await hosts.stop(host.id) is None
        assert host.id in await _running(hosts, owner)
        assert (await host.run(PROBE)).stdout.split() == [
            "open-1.1.1.1",
            "open-8.8.8.8",
            "resolves",
        ]
        echoed = await host.run(["sh", "-c", "cat; exit 3"], input=b"secret")
        assert (echoed.stdout, echoed.exit_code) == ("secret", 3)
        with pytest.raises(UnsupportedCapabilityError):
            await host.snapshot()
        host_id = host.id
        await host.run(["shutdown", "-h", "now"])
        stop = await _stop_of(hosts, host_id)
    assert stop.reason is StopReason.GUEST_EXIT, stop
    assert host_id not in await _running(hosts, owner)


# What the host itself reaches, as `curl` sees it: the HTTP status of each request, or 000 when
# no connection carried one. `$1` is the relay, as a proxy URL. The relay answers a plain HTTP
# request it refuses with a 403 of its own. PyPI would answer one for its front page with a
# redirect to HTTPS, so a 403 for that page is the relay's.
_REACHES = """
status() { curl -s -m 15 -o /dev/null -w '%{http_code}' "$@" || true; echo; }
echo "direct-name $(status https://pypi.org/simple/pip/)"
echo "direct-address $(status -k https://1.1.1.1/)"
echo "listed-name $(status -x "$1" https://pypi.org/simple/pip/)"
echo "under-wildcard $(status -x "$1" https://www.python.org/)"
echo "wildcard-domain-itself $(status -x "$1" https://python.org/)"
echo "other-name $(status -x "$1" https://example.com/)"
echo "listed-name-plain-http $(status -x "$1" http://pypi.org/)"
echo "other-name-plain-http $(status -x "$1" http://example.com/)"
echo "listed-name-another-port $(status -x "$1" https://pypi.org:8443/)"
echo "listed-address $(status -x "$1" -k https://1.1.1.1/)"
echo "other-address $(status -x "$1" -k https://1.0.0.1/)"
echo "other-name-in-a-listed-tunnel $(status -x "$1" -k --connect-to example.com:443:pypi.org:443 https://example.com/)"
"""


async def test_an_allowlisted_host_reaches_only_its_relay_which_holds_it_to_the_list() -> None:
    """From the host itself, as a process that escaped its container would be: nothing is
    reachable directly, by name or by address, and the relay carries TLS on port 443 to the
    listed names and anything to the listed address, and nothing else: not a wildcard's own
    domain, not plain HTTP to a listed name or to any other, not a listed name on another
    port, and not another name greeted inside a listed name's tunnel."""
    hosts = await _hosts()
    owner = _owner()
    network = HostNetwork.only(
        "1.1.1.1/32",
        domains=("pypi.org", "*.python.org"),
        tolerate=RUNTIME_GAPS | RELAY_DOMAIN_GAPS,
    )
    async with hosts.host(_request(1800.0, network, owner)) as host:
        relay = host.egress_relay
        assert relay is not None
        probed = await host.run(
            ["bash", "-c", _REACHES, "probe", f"http://{relay.address}:{relay.port}"],
            timeout_s=300.0,
        )
        assert len(await _running(hosts, owner)) == 2, "the host and its relay"
    reached = dict(line.split() for line in probed.stdout.splitlines())
    assert (reached["direct-name"], reached["direct-address"]) == ("000", "000"), probed.stderr
    assert reached["listed-name"] == "200" and reached["under-wildcard"] == "200", reached
    assert reached["listed-address"] != "000", "an address is carried on any port"
    assert [
        reached[name]
        for name in (
            "wildcard-domain-itself",
            "other-name",
            "other-address",
            "other-name-in-a-listed-tunnel",
        )
    ] == ["000"] * 4, reached
    for refused in (
        "listed-name-plain-http",
        "other-name-plain-http",
        "listed-name-another-port",
    ):
        assert reached[refused] in ("000", "403"), (
            f"a name is carried as TLS on port 443 only, not {refused}: {reached}"
        )
    with anyio.fail_after(180):
        while await _running(hosts, owner):
            await anyio.sleep(3)


async def test_a_blocked_host_reaches_only_its_declared_gaps_and_expires_at_its_deadline() -> None:
    hosts = await _hosts()
    owner = _owner()
    with pytest.raises(UnsupportedCapabilityError, match="provider_registry"):
        async with hosts.host(_request(480.0, HostNetwork.blocked(), owner)):
            pass
    host_id = ""
    probe: list[str] = []
    started = time.monotonic()
    with pytest.raises(HostExpired):
        async with hosts.host(
            _request(480.0, HostNetwork.blocked(tolerate=RUNTIME_GAPS), owner)
        ) as host:
            host_id = host.id
            probe = (await host.run(PROBE)).stdout.split()
            await anyio.sleep(900)
    assert time.monotonic() - started < 480.0, "cancelled before the deadline"
    assert probe == ["blocked-1.1.1.1", "blocked-8.8.8.8", "no-dns"]
    stop = await _stop_of(hosts, host_id)
    assert stop.reason is StopReason.LIFETIME, stop
