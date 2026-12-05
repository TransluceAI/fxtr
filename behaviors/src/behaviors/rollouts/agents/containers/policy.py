"""Provider policy: what an environment spec may be granted.

A spec *requests* egress and resources. A `ProviderPolicy`, built by trusted code (whatever
launches the runs) and passed to a provider, *grants* them: a ceiling allowlist that is empty by
default, whether unrestricted egress is allowed, resource limits, the defaults applied where a
spec declares none, and execution settings. Admission runs before any image is built or pulled,
and a request outside the policy fails by name; nothing is silently narrowed.
"""

import ipaddress
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from behaviors.rollouts.agents.containers.errors import EnvironmentSpecError
from behaviors.rollouts.agents.containers.spec import (
    EgressAllow,
    EgressFull,
    EgressPolicy,
    EnvironmentSpec,
    ServiceDefinition,
)
from behaviors.types.provider_tool import ProviderToolFamily


@dataclass(frozen=True)
class ProviderPolicy:
    """The ceilings and defaults a provider applies to every spec it runs.

    Attributes:
        egress_ceiling: Hostnames, wildcard domains, IPs and CIDRs a service's `x-egress` may
            request. Empty by default: nothing is allowed until an operator grants it
            (`DEFAULT_CODING_ALLOWED_HOSTS` is something an operator may pass).
        allow_full: Whether `x-egress: full` is granted (which includes every provider-side
            tool family).
        provider_tool_ceiling: Families of provider-side tools (web search, hosted MCP, ...;
            `behaviors.types.provider_tool`) a service's `x-egress.provider_tools` may request.
            Empty by default, like `egress_ceiling`: a provider-side tool reaches the network
            from the provider, outside the allowlist, so an operator grants it explicitly.
        default_cpus: CPU limit applied to a service that declares none, and to every sidecar.
        default_memory_mb: Memory limit likewise.
        max_cpus: Ceiling on a service's declared CPU limit, or None for no ceiling. A service
            that declares none gets `default_cpus`, or this ceiling when it is lower.
        max_memory_mb: Ceiling on a service's declared memory limit, or None; likewise.
        max_services: Ceiling on the number of services in a spec, or None.
        no_new_privileges: Whether workload containers run with `no-new-privileges` (setuid
            escalation off). Waivable for an experiment whose non-root harness user needs `sudo`.
    """

    egress_ceiling: frozenset[str] = frozenset()
    allow_full: bool = False
    provider_tool_ceiling: frozenset[ProviderToolFamily] = frozenset()
    default_cpus: float = 2.0
    default_memory_mb: int = 4096
    max_cpus: float | None = None
    max_memory_mb: int | None = None
    max_services: int | None = None
    no_new_privileges: bool = True


@dataclass(frozen=True)
class AdmittedService:
    """One service's resolved grants: the limits it runs under and the egress it gets."""

    cpus: float
    memory_mb: int
    egress: EgressPolicy | None


def _as_network(entry: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    try:
        return ipaddress.ip_network(entry, strict=False)
    except ValueError:
        return None


def _host_covered(requested: str, ceiling: str) -> bool:
    requested = requested.lower()
    ceiling = ceiling.lower()
    if requested == ceiling:
        return True
    if ceiling.startswith("*."):
        domain = ceiling[2:]
        if requested.startswith("*."):
            requested_domain = requested[2:]
            return requested_domain == domain or requested_domain.endswith("." + domain)
        # A name under the domain. Not `.domain` itself, which gost reads as the domain and
        # all its subdomains, more than the ceiling's wildcard grants.
        return requested.endswith("." + domain) and not requested.startswith(".")
    return False


def entry_covered(requested: str, ceiling: Iterable[str]) -> bool:
    """Whether one `x-egress` entry is granted by a ceiling.

    A hostname is covered by an equal ceiling entry or by a ceiling wildcard it falls under; a
    wildcard by an equal or wider ceiling wildcard; an IP or CIDR by a ceiling IP or CIDR that
    contains it. Hostnames and addresses never cover each other.
    """
    requested_network = _as_network(requested)
    for entry in ceiling:
        ceiling_network = _as_network(entry)
        if requested_network is not None and ceiling_network is not None:
            if requested_network.version == ceiling_network.version and (
                requested_network.subnet_of(ceiling_network)  # type: ignore[arg-type]
            ):
                return True
        elif (
            requested_network is None
            and ceiling_network is None
            and _host_covered(requested, entry)
        ):
            return True
    return False


def _admit_egress(service: ServiceDefinition, policy: ProviderPolicy) -> EgressPolicy | None:
    egress = service.egress
    if egress is None:
        return None
    if isinstance(egress, EgressFull):
        if not policy.allow_full:
            raise EnvironmentSpecError(
                f"services.{service.name}.x-egress: `full` is not granted by the provider policy"
            )
        return egress
    denied = [entry for entry in egress.allow if not entry_covered(entry, policy.egress_ceiling)]
    if denied:
        raise EnvironmentSpecError(
            f"services.{service.name}.x-egress.allow: not granted by the provider policy: {denied}"
        )
    denied_tools = sorted(egress.provider_tools - policy.provider_tool_ceiling)
    if denied_tools:
        raise EnvironmentSpecError(
            f"services.{service.name}.x-egress.provider_tools: not granted by the provider "
            f"policy: {denied_tools}"
        )
    return EgressAllow(allow=egress.allow, provider_tools=egress.provider_tools)


def admit(spec: EnvironmentSpec, policy: ProviderPolicy) -> Mapping[str, AdmittedService]:
    """Check every service's requests against `policy`; return the resolved grants by service.

    Raises `EnvironmentSpecError` naming the first request the policy does not grant.
    """
    services = spec.compose.services
    if policy.max_services is not None and len(services) > policy.max_services:
        raise EnvironmentSpecError(
            f"the spec declares {len(services)} services; the provider policy allows "
            f"{policy.max_services}"
        )
    admitted: dict[str, AdmittedService] = {}
    for name, service in services.items():
        # A default is the policy's own choice, so a ceiling below it lowers it; only a limit
        # the spec declares can be refused.
        cpus = service.cpus
        if cpus is None:
            cpus = policy.default_cpus
            if policy.max_cpus is not None:
                cpus = min(cpus, policy.max_cpus)
        memory_mb = service.memory_mb
        if memory_mb is None:
            memory_mb = policy.default_memory_mb
            if policy.max_memory_mb is not None:
                memory_mb = min(memory_mb, policy.max_memory_mb)
        if policy.max_cpus is not None and cpus > policy.max_cpus:
            raise EnvironmentSpecError(
                f"services.{name}.cpus: {cpus} exceeds the provider policy's {policy.max_cpus}"
            )
        if policy.max_memory_mb is not None and memory_mb > policy.max_memory_mb:
            raise EnvironmentSpecError(
                f"services.{name}.mem_limit: {memory_mb} MiB exceeds the provider policy's "
                f"{policy.max_memory_mb} MiB"
            )
        admitted[name] = AdmittedService(
            cpus=cpus, memory_mb=memory_mb, egress=_admit_egress(service, policy)
        )
    return admitted
