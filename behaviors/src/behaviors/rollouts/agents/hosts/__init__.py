"""The host layer: Docker hosts obtained from a compute provider, through one interface."""

from behaviors.rollouts.agents.hosts.admission import check_fits, check_request
from behaviors.rollouts.agents.hosts.egress import egress_host_network
from behaviors.rollouts.agents.hosts.images import (
    ImageStep,
    InMemorySnapshotIndex,
    SnapshotImages,
    SnapshotIndex,
    SnapshotRecord,
)
from behaviors.rollouts.agents.hosts.interfaces import (
    Host,
    HostError,
    HostExpired,
    HostImage,
    HostLimits,
    HostNetwork,
    HostProvider,
    HostRequest,
    HostStop,
    HostStopped,
    NetworkGap,
    NetworkKind,
    StopReason,
)
from behaviors.rollouts.agents.hosts.provider import HostedDockerProvider
from behaviors.rollouts.agents.hosts.retention import (
    ArtifactUse,
    Pin,
    PinError,
    PinState,
    Retention,
    artifacts_of,
    is_reclaimable,
    pin_is_live,
    reclaimable,
)

__all__ = [
    "ArtifactUse",
    "Host",
    "HostError",
    "HostExpired",
    "HostImage",
    "HostLimits",
    "HostNetwork",
    "HostProvider",
    "HostRequest",
    "HostStop",
    "HostStopped",
    "HostedDockerProvider",
    "ImageStep",
    "InMemorySnapshotIndex",
    "NetworkGap",
    "NetworkKind",
    "Pin",
    "PinError",
    "PinState",
    "Retention",
    "SnapshotImages",
    "SnapshotIndex",
    "SnapshotRecord",
    "StopReason",
    "artifacts_of",
    "check_fits",
    "check_request",
    "egress_host_network",
    "is_reclaimable",
    "pin_is_live",
    "reclaimable",
]
