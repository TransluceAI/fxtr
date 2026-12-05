"""The checks that run before any host exists: a request against what its provider offers, and an
environment's services against the host they would share.

Both name every problem at once and raise before anything is obtained, built or pulled, so a
request for more than a provider offers (a run longer than its cap, more memory than its largest
machine, a network policy it can't enforce) costs nothing.
"""

from collections.abc import Mapping

from behaviors.rollouts.agents.containers.errors import (
    EnvironmentSpecError,
    UnsupportedCapabilityError,
)
from behaviors.rollouts.agents.containers.policy import AdmittedService
from behaviors.rollouts.agents.driver_watch import check_timeout
from behaviors.rollouts.agents.hosts.interfaces import (
    HostLimits,
    HostNetwork,
    HostRequest,
    NetworkGap,
)


def network_problem(limits: HostLimits, network: HostNetwork) -> str | None:
    """Why `limits`' provider can't give a host `network`, or None when it can."""
    if network.kind not in limits.networks:
        offered = sorted(limits.networks)
        return f"it has no {network.kind} network policy (it offers {offered})"
    gaps = limits.networks[network.kind]
    if network.domains:
        if limits.domain_gaps is None:
            return (
                "its allowlist network policy takes addresses only, not names "
                f"({', '.join(network.domains)})"
            )
        gaps = gaps | limits.domain_gaps
        if not any(domain.startswith("*.") for domain in network.domains):
            gaps = gaps - {NetworkGap.WILDCARD_APEX}
    gaps = gaps - network.tolerate
    if gaps:
        named = ", ".join(sorted(gap.value for gap in gaps))
        return (
            f"its {network.kind} network policy leaves {named} reachable; name the gaps in "
            "HostNetwork(tolerate=...) to accept them"
        )
    return None


def check_request(limits: HostLimits, request: HostRequest) -> None:
    """Raise `UnsupportedCapabilityError` if `limits`' provider can't serve `request`."""
    problems: list[str] = []
    try:
        check_timeout(request.driver_timeout_s)
    except ValueError as exc:
        problems.append(str(exc))
    if request.lifetime_s <= limits.teardown_reserve_s:
        problems.append(
            f"a host needs a lifetime over the {limits.teardown_reserve_s:g}s its teardown takes"
        )
    if limits.max_lifetime_s is not None and request.lifetime_s > limits.max_lifetime_s:
        problems.append(
            f"a lifetime of {request.lifetime_s:g}s is over its {limits.max_lifetime_s:g}s cap"
        )
    if request.cpus > limits.max_cpus:
        problems.append(f"{request.cpus:g} CPUs is over its {limits.max_cpus:g}")
    if request.memory_mb > limits.max_memory_mb:
        problems.append(f"{request.memory_mb} MiB of memory is over its {limits.max_memory_mb}")
    if request.disk_gb > limits.max_disk_gb:
        problems.append(f"{request.disk_gb} GB of disk is over its {limits.max_disk_gb}")
    network = network_problem(limits, request.network)
    if network is not None:
        problems.append(network)
    if request.image is not None and request.image.provider != limits.provider:
        problems.append(f"the image {request.image.reference} was made by {request.image.provider}")
    if problems:
        raise UnsupportedCapabilityError(
            f"{limits.provider} can't provide this host: " + "; ".join(problems)
        )


def check_fits(
    admitted: Mapping[str, AdmittedService],
    *,
    cpus: float,
    memory_mb: int,
    memory_reserve_mb: int,
    host: str,
) -> None:
    """Refuse an environment whose services' limits (as admitted, defaults included) don't fit
    the host: their memory plus the host's reserve within its memory, their CPU caps within its
    CPUs. `host` names the host for the error."""
    wanted_cpus = sum(grant.cpus for grant in admitted.values())
    wanted_memory_mb = sum(grant.memory_mb for grant in admitted.values())
    problems: list[str] = []
    if wanted_cpus > cpus:
        problems.append(f"CPU limits total {wanted_cpus:g}, over its {cpus:g} vCPUs")
    if wanted_memory_mb + memory_reserve_mb > memory_mb:
        problems.append(
            f"memory limits total {wanted_memory_mb} MiB, which with the host's "
            f"{memory_reserve_mb} MiB reserve is over its {memory_mb} MiB"
        )
    if problems:
        raise EnvironmentSpecError(
            f"the environment doesn't fit {host}: "
            + "; ".join(problems)
            + " (services without limits get the policy's defaults)"
        )
