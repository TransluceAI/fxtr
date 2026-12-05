"""The egress relay of one runtime host: what holds a host on EC2 to its allowlist from outside.

A security group takes addresses, not names, so a runtime host can't be given "only
`pypi.org`" as a rule of its own. Instead it is given no route but the registry and one address
and port: a relay on a second instance leased for it alone (`HostProfile.RELAY`, in the build
VPC, with open egress), which runs `containers.egress`'s relay with the host's allowlist. The
sidecars on the runtime host send what they let through to it (`Host.egress_relay`), and a
process that escaped its container finds the same relay and nothing else. The relay's security
group lets only that runtime host reach its port. Nothing untrusted runs on the relay's
instance, and it is terminated with the host it serves.

The relay also answers DNS for the names it carries. A runtime host's own resolver, behind the
runtime VPC's DNS firewall, answers for the registry and nothing else, and a workload has to
resolve a name before it connects; so the sidecars' containers use the relay as their resolver,
and it gives an answer for a listed name and none for any other. Its DNS port is published on
the instance's private address alone, which is where the instance's public address arrives and
which the instance's own stub resolver does not hold.

The relay runs as a container of the sidecar's pinned image, pulled by digest from Docker Hub
when the relay starts (its instance has open egress). It is started with `--restart always`, so
a relay that crashes comes back with the same allowlist.
"""

import ipaddress

import anyio

from behaviors.rollouts.agents.containers.compose_cli import DockerCommandError
from behaviors.rollouts.agents.containers.egress import (
    EGRESS_READY_FILE,
    EGRESS_SIDECAR_IMAGE,
    RELAY_PORT,
    render_egress_relay_script,
)
from behaviors.rollouts.agents.ec2.lease import Ec2HostLease, LeaseError
from behaviors.rollouts.agents.hosts.interfaces import HostNetwork

CONTAINER = "behaviors-egress-relay"
_PULL_TIMEOUT_S = 300.0
_READY_TIMEOUT_S = 60.0


async def start_relay(lease: Ec2HostLease, network: HostNetwork, port: int = RELAY_PORT) -> None:
    """Run the relay for `network` (an allowlist) on `lease`'s host, listening on `port`, and
    return once it accepts connections. Raises `LeaseError` if it can't be started."""
    if network.kind != "allowlist":
        raise ValueError(f"a relay enforces an allowlist, not a {network.kind} network")
    script = render_egress_relay_script(network.cidrs, network.domains, port=port, resolve=True)
    addresses = await lease.run(["hostname", "-I"], timeout_s=30.0)
    private = addresses.stdout.split()[0] if addresses.stdout.split() else ""
    try:
        ipaddress.IPv4Address(private)
    except ValueError as exc:
        raise LeaseError(
            f"could not read the private address of {lease.instance_id}: "
            f"{(addresses.stdout + addresses.stderr).strip()[-200:]!r}"
        ) from exc
    try:
        async with lease.docker_connection() as connection:
            await connection.check(["pull", EGRESS_SIDECAR_IMAGE], timeout_s=_PULL_TIMEOUT_S)
            await connection.check(
                [
                    *("run", "-d", "--name", CONTAINER, "--restart", "always"),
                    *("--cap-add", "NET_ADMIN", "--security-opt", "no-new-privileges"),
                    *("-p", f"{port}:{port}"),
                    *("-p", f"{private}:53:53/udp", "-p", f"{private}:53:53/tcp"),
                    *("--entrypoint", "sh"),
                    *(EGRESS_SIDECAR_IMAGE, "-c", script),
                ],
                timeout_s=120.0,
            )
            with anyio.move_on_after(_READY_TIMEOUT_S):
                while True:
                    code, _, _ = await connection.run(
                        ["exec", CONTAINER, "test", "-f", EGRESS_READY_FILE], timeout_s=30.0
                    )
                    if code == 0:
                        return
                    await anyio.sleep(0.5)
            _, logs, errors = await connection.run(["logs", "--tail", "20", CONTAINER])
    except DockerCommandError as exc:
        raise LeaseError(
            f"the egress relay on {lease.instance_id} could not be started: {exc}"
        ) from exc
    raise LeaseError(
        f"the egress relay on {lease.instance_id} was not ready in {_READY_TIMEOUT_S:g}s: "
        f"{(logs + errors).strip()[-2000:]}"
    )
