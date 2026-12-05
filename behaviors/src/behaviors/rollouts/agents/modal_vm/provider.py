"""The host layer's provider on Modal, assembled: `modal_docker_provider`."""

from typing import Literal

from behaviors.rollouts.agents.containers.policy import ProviderPolicy
from behaviors.rollouts.agents.driver_watch import DEFAULT_DRIVER_TIMEOUT_S
from behaviors.rollouts.agents.hosts.images import ImageStep, InMemorySnapshotIndex, SnapshotImages
from behaviors.rollouts.agents.hosts.interfaces import HostNetwork, HostRequest, NetworkGap
from behaviors.rollouts.agents.hosts.provider import DEFAULT_LIFETIME_S, HostedDockerProvider
from behaviors.rollouts.agents.modal_vm.hosts import ModalHosts, ModalSnapshotIndex
from behaviors.rollouts.agents.modal_vm.store import ModalStore
from behaviors.rollouts.agents.modal_vm.store_images import StoreImages
from behaviors.rollouts.agents.modal_vm.vms import DISK_GB, ModalVms

_BUILD_LIFETIME_S = 3600.0


def modal_docker_provider(
    *,
    app_name: str = "behaviors-docker-hosts",
    environment_name: str | None = None,
    cpus: float = 2,
    memory_mb: int = 8192,
    build_cpus: float = 4,
    build_memory_mb: int = 16384,
    policy: ProviderPolicy | None = None,
    lifetime_s: float = DEFAULT_LIFETIME_S,
    egress_network: HostNetwork | Literal["allowlists"] | None = "allowlists",
    images: Literal["store", "snapshot"] = "store",
    store: ModalStore | None = None,
    shared_snapshots: bool = True,
    owner: str = "behaviors",
    driver_timeout_s: float | None = DEFAULT_DRIVER_TIMEOUT_S,
) -> HostedDockerProvider:
    """A `HostedDockerProvider` on Modal VM sandboxes, needing nothing but a Modal account.

    An environment is prepared on a build host with an open network; each run boots its own
    host from a snapshot holding its images, with its network blocked, so nothing on the host or
    in its containers has a route anywhere. The run's model traffic leaves through the proxy's
    exec-tunneled listener, which needs no network.

    The exception is an environment in which `policy` granted a service egress (its
    `x-egress`). Each such service reaches only its own allowlist, through its sidecar, and its
    host reaches only what those allowlists name between them, which Modal enforces outside the
    VM, so a process that escaped its container is still held to that. Services without egress
    still have no route. As through a sidecar, a hostname on an allowlist is reachable over
    HTTPS (TLS on port 443) only, not plain HTTP. The outer boundary is wider than a sidecar's
    in three ways, which this provider accepts on the caller's behalf (`egress_tolerate`):
    Modal's resolver answers the host for any name, so data can leave in the names asked; a
    wildcard also admits the domain itself; and a CDN at a listed name's address can be asked
    for another site it hosts (`modal_vm/hosts.py` has what was measured).

    Every VM hears from this process while it is in use and ends itself `driver_timeout_s` after
    it last did, so a driver that is killed, or whose machine sleeps or loses its connection for
    that long, leaves nothing running; `lifetime_s` bounds a VM in every other case.

    With `images="store"`, the built images are kept in the installation's store (a Volume of
    OCI layouts, `store.py`), and the snapshot is only a cache of a VM that loaded them
    (`StoreImages`). With `images="snapshot"`, the snapshot of the build host is the only copy
    (`SnapshotImages`).

    Args:
        app_name: The Modal app the sandboxes belong to, created if it doesn't exist.
        environment_name: The Modal environment, or None for the configured default.
        cpus: Each runtime host's CPUs, which its services' limits must fit.
        memory_mb: Its memory.
        build_cpus: The build host's CPUs.
        build_memory_mb: Its memory.
        policy: What specs may be granted (default: `ProviderPolicy()`).
        lifetime_s: Each environment's lifetime, at most Modal's 24 hours.
        egress_network: The network of a host whose environment has a service with egress.
            `"allowlists"` (the default) is what its services' allowlists name and nothing
            else. `HostNetwork.open()` leaves the host itself unrestricted, so that only the
            sidecars narrow each service to its allowlist. None refuses such environments.
        images: How images get to runtime hosts: through the installation's store, or as a
            snapshot of the build host.
        store: The installation's store, for `images="store"` (default: `ModalStore` with its
            default names, in `environment_name`).
        shared_snapshots: For `images="snapshot"`: keep the record of prepared environments in
            a Modal Dict, so a spec any driver prepared starts without a rebuild for every
            driver in the Modal environment. False keeps it in this process only.
        owner: Recorded on every host.
        driver_timeout_s: How long a build or runtime VM outlives this process once it stops
            hearing from it (default: 5 minutes), or None to leave such a VM to its lifetime.
    """
    vms = ModalVms(app_name=app_name, environment_name=environment_name)
    hosts = ModalHosts(vms)
    step: ImageStep
    if images == "store":
        step = StoreImages(
            vms,
            store if store is not None else ModalStore(environment_name=environment_name),
            policy=policy if policy is not None else ProviderPolicy(),
            build_cpus=build_cpus,
            build_memory_mb=build_memory_mb,
            build_lifetime_s=_BUILD_LIFETIME_S,
            owner=owner,
            driver_timeout_s=driver_timeout_s,
        )
    else:
        step = SnapshotImages(
            hosts,
            build=HostRequest(
                cpus=build_cpus,
                memory_mb=build_memory_mb,
                disk_gb=DISK_GB,
                lifetime_s=_BUILD_LIFETIME_S,
                network=HostNetwork.open(),
                owner=owner,
                driver_timeout_s=driver_timeout_s,
            ),
            policy=policy if policy is not None else ProviderPolicy(),
            index=(
                ModalSnapshotIndex(environment_name=environment_name)
                if shared_snapshots
                else InMemorySnapshotIndex()
            ),
        )
    return HostedDockerProvider(
        hosts=hosts,
        images=step,
        cpus=cpus,
        memory_mb=memory_mb,
        disk_gb=DISK_GB,
        lifetime_s=lifetime_s,
        network=HostNetwork.blocked(),
        egress_network=egress_network,
        egress_tolerate=frozenset(
            {NetworkGap.PROVIDER_DNS, NetworkGap.DOMAIN_FRONTING, NetworkGap.WILDCARD_APEX}
        ),
        owner=owner,
        driver_timeout_s=driver_timeout_s,
    )
