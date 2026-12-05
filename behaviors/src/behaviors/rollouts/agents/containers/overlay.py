"""The Docker provider's overlay: the compose file that actually runs.

The author's `compose.yaml` is what the environment's identity hashes; the provider emits a
second file next to it with what containment needs added:

* per `x-egress: {allow: [...]}` service, a compose-owned non-internal network that only its
  sidecar joins (the service's uplink) and a sidecar service running the gost + nftables script
  attached to that uplink and to every network the service declared, carrying the service's name
  as its alias on each; the service itself gets `network_mode: "service:<sidecar>"`, depends on the
  sidecar being healthy, and loses its `networks:` (they moved to the sidecar);
* per `x-egress: full` service, the same arrangement with a sidecar that runs no gost and no
  redirect: it owns the namespace so the run's proxy listener can be refused from peers, and
  routes everything else as is;
* on every workload container, `cap_drop: [NET_RAW]`, `no-new-privileges`, `init: true`,
  `pull_policy: never`, and the resource limits the policy resolved;
* every service the provider built (`build:`, `x-layer`) running the content-addressed tag;
* the author's internal networks declared `external`, since the provider pre-creates them (the
  sidecar script needs their CIDRs, and isolated gateway mode is a create-time option).

Generated names carry the `egress-` prefix, which the lint denies to authors. Author strings are
copied through untouched; only strings the overlay itself emits are encoded for compose's
interpolation (`$` as `$$`).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from behaviors.rollouts.agents.containers.egress import (
    EGRESS_READY_FILE,
    EGRESS_SIDECAR_IMAGE,
    EgressRelay,
    render_egress_sidecar_script,
    render_uplink_sidecar_script,
)
from behaviors.rollouts.agents.containers.errors import UnsupportedCapabilityError
from behaviors.rollouts.agents.containers.policy import AdmittedService
from behaviors.rollouts.agents.containers.spec import (
    EgressAllow,
    EgressPolicy,
    EnvironmentSpec,
    ServiceDefinition,
    thaw_json,
)
from behaviors.types.json import JSONObject, JSONValue

# Keys the overlay owns or rewrites; everything else in the author's normalized service is
# copied through.
_REPLACED_SERVICE_KEYS = frozenset(
    {"x-egress", "x-layer", "build", "networks", "depends_on", "cpus", "mem_limit", "network_mode"}
)


def sidecar_name(service: str) -> str:
    return f"egress-{service}"


def uplink_name(service: str) -> str:
    return f"egress-{service}"


def external_network_name(project: str, network: str) -> str:
    return f"{project}-{network}"


def encode_for_compose(text: str) -> str:
    """Encode an overlay-emitted string so compose's interpolation reproduces it verbatim."""
    return text.replace("$", "$$")


@dataclass(frozen=True)
class OverlayOptions:
    """Everything the overlay needs beyond the spec.

    Attributes:
        project: The compose project name.
        admitted: The policy's resolved grants per service.
        internal_cidrs: IPv4 CIDR of each pre-created internal network, by author name.
        images: The image each listed service runs in place of what the spec names (a resolved
            reference, or a built or layered image); unlisted services run their pinned `image:`.
        sidecar_cpus: CPU limit for every generated sidecar.
        sidecar_memory_mb: Memory limit for every generated sidecar.
        host_gateway: The host's name as seen from containers when the proxy is served on the
            host (`host.docker.internal`), or None for the in-container listener placement.
        listener_port: The in-container proxy listener's port, refused from non-loopback
            interfaces on every sidecar.
        no_new_privileges: Whether workload containers run with `no-new-privileges`.
        sidecar_image: The gost image reference.
        relay: Where every allowlist sidecar sends what it lets through, for a daemon on a
            machine with no route of its own (`egress.EgressRelay`); None lets each sidecar
            connect out directly. A relay that resolves names is also the sidecars' resolver.
    """

    project: str
    admitted: Mapping[str, AdmittedService]
    internal_cidrs: Mapping[str, str]
    images: Mapping[str, str]
    sidecar_cpus: float
    sidecar_memory_mb: int
    host_gateway: str | None = None
    listener_port: int = 8971
    no_new_privileges: bool = True
    sidecar_image: str = EGRESS_SIDECAR_IMAGE
    relay: EgressRelay | None = None


def _security_options(options: OverlayOptions) -> list[JSONValue]:
    return ["no-new-privileges:true"] if options.no_new_privileges else []


def _network_attachments(
    service: ServiceDefinition, *, extra_aliases: tuple[str, ...] = ()
) -> JSONObject:
    attachments: JSONObject = {}
    for network, aliases in service.networks.items():
        merged = tuple(dict.fromkeys((*extra_aliases, *aliases)))
        attachments[network] = {"aliases": list(merged)} if merged else None
    return attachments


def _depends_on(service: ServiceDefinition) -> JSONObject:
    normalized = service.normalized.get("depends_on")
    if isinstance(normalized, Mapping):
        return cast(JSONObject, thaw_json(normalized))
    return {
        name: {"condition": condition, "required": True}
        for name, condition in service.depends_on.items()
    }


def _sidecar(
    service: ServiceDefinition, egress: EgressPolicy, options: OverlayOptions
) -> JSONObject:
    if isinstance(egress, EgressAllow):
        script = render_egress_sidecar_script(
            egress.allow,
            internal_cidrs=[options.internal_cidrs[network] for network in service.networks],
            local_only_ports=[options.listener_port],
            host_gateway=options.host_gateway,
            relay=options.relay,
        )
    elif options.relay is not None:
        raise UnsupportedCapabilityError(
            f"service {service.name!r} is granted unrestricted egress, which a relay with an "
            "allowlist can't carry"
        )
    else:
        script = render_uplink_sidecar_script([options.listener_port])
    networks: JSONObject = {uplink_name(service.name): None}
    networks.update(_network_attachments(service, extra_aliases=(service.name,)))
    sidecar: JSONObject = {
        "image": options.sidecar_image,
        "entrypoint": ["sh", "-c", encode_for_compose(script)],
        "cap_add": ["NET_ADMIN"],
        "init": True,
        "pull_policy": "never",
        "restart": "no",
        "cpus": options.sidecar_cpus,
        "mem_limit": f"{options.sidecar_memory_mb}m",
        "healthcheck": {
            "test": ["CMD", "test", "-f", EGRESS_READY_FILE],
            "interval": "1s",
            "timeout": "2s",
            "retries": 60,
            "start_period": "0s",
        },
        "networks": networks,
    }
    if options.no_new_privileges:
        sidecar["security_opt"] = _security_options(options)
    if options.host_gateway is not None:
        sidecar["extra_hosts"] = [f"{options.host_gateway}:host-gateway"]
    if options.relay is not None and options.relay.resolves:
        # The service shares this container's resolver configuration with its namespace.
        sidecar["dns"] = [options.relay.address]
    return sidecar


def render_overlay(spec: EnvironmentSpec, options: OverlayOptions) -> JSONObject:
    """The generated compose document for `spec` under `options`."""
    services: JSONObject = {}
    networks: JSONObject = {
        network: {"external": True, "name": external_network_name(options.project, network)}
        for network in spec.compose.networks
    }
    for name, service in spec.compose.services.items():
        admitted = options.admitted[name]
        rendered: JSONObject = {
            key: thaw_json(value)
            for key, value in service.normalized.items()
            if key not in _REPLACED_SERVICE_KEYS
        }
        if name in options.images:
            rendered["image"] = options.images[name]
        rendered["cap_drop"] = ["NET_RAW"]
        rendered["init"] = True
        rendered["pull_policy"] = "never"
        rendered["cpus"] = admitted.cpus
        rendered["mem_limit"] = f"{admitted.memory_mb}m"
        if options.no_new_privileges:
            rendered["security_opt"] = _security_options(options)
        depends_on = _depends_on(service)
        egress = admitted.egress
        if egress is not None:
            sidecar = sidecar_name(name)
            services[sidecar] = _sidecar(service, egress, options)
            networks[uplink_name(name)] = {"driver": "bridge"}
            rendered["network_mode"] = f"service:{sidecar}"
            depends_on[sidecar] = {"condition": "service_healthy", "required": True}
        elif service.network_mode_none:
            rendered["network_mode"] = "none"
        else:
            rendered["networks"] = _network_attachments(service)
        if depends_on:
            rendered["depends_on"] = depends_on
        services[name] = rendered
    document: JSONObject = {"services": services}
    if networks:
        document["networks"] = networks
    if spec.compose.volumes:
        document["volumes"] = {volume: {} for volume in spec.compose.volumes}
    return document
