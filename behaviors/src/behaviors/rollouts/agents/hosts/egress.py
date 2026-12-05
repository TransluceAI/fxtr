"""What a host must be able to reach for its environment's egress grants, and no more.

Inside a host, each service that was granted egress is held to its own allowlist by its sidecar
(`containers/egress.py`). That boundary is the container's: a process that escaped its container
would be on the host, past every sidecar. `egress_host_network` compiles the grants of one
environment into the `HostNetwork` its host is requested with, which the provider enforces
outside the guest, so that the machine as a whole reaches only what its services' allowlists
name:

* no service with egress, or only empty allowlists: nothing is needed (None), and the host gets
  the provider's network for environments without egress;
* an unrestricted grant (`x-egress: full`): an open host, since nothing narrower carries it;
* otherwise the union of the allowlists: IPv4 addresses and CIDRs as `HostNetwork.cidrs`,
  hostnames and wildcard domains as `HostNetwork.domains`. IPv6 entries are left out, since the
  sidecars carry IPv4 only.

The translation is deliberate about where the two boundaries differ, and a host has only the
guarantee of the outer one once a container is escaped:

* The union is per host, not per service: an escaped process reaches what any service of its
  environment could.
* A name means the same outside as inside: HTTPS on port 443 and nothing else. A sidecar
  carries that much to a listed hostname and so does `HostNetwork.domains`, so a service
  reaches the same things whether its host is held to the allowlists or left open.
* Where a provider's own matching is wider than what was granted (it can't tell a fronted
  request apart, or its wildcards take in the domain itself), it declares that as a gap of its
  policy, and the request is refused unless the caller names the gap in `tolerate`.
* A provider that cannot enforce the result at all (no allowlist policy, or one without names)
  refuses the request at admission. Nothing is widened to make it fit.

What this does not establish: IPv6 (the hosts measured had none, even with an open network),
data leaving in DNS queries where a provider's resolver stays reachable, and whatever a listed
host itself will forward or redirect to.
"""

import ipaddress
from collections.abc import Mapping

from behaviors.rollouts.agents.containers.policy import AdmittedService
from behaviors.rollouts.agents.containers.spec import EgressFull
from behaviors.rollouts.agents.hosts.interfaces import HostNetwork, NetworkGap


def egress_host_network(
    admitted: Mapping[str, AdmittedService],
    *,
    tolerate: frozenset[NetworkGap] = frozenset(),
) -> HostNetwork | None:
    """The network the host of an environment with these grants needs, or None when its
    services need no route out. `tolerate` is put on an allowlist as the provider gaps the
    caller accepts (`HostNetwork.tolerate`)."""
    cidrs: set[str] = set()
    domains: set[str] = set()
    for grant in admitted.values():
        if grant.egress is None:
            continue
        if isinstance(grant.egress, EgressFull):
            return HostNetwork.open()
        for entry in grant.egress.allow:
            try:
                network = ipaddress.ip_network(entry, strict=False)
            except ValueError:
                domains.add(entry.lower())
                continue
            if network.version == 4:
                cidrs.add(str(network))
    if not cidrs and not domains:
        return None
    return HostNetwork.only(*sorted(cidrs), domains=sorted(domains), tolerate=tolerate)
