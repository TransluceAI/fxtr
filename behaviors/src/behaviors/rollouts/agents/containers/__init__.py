"""Container layer for agent rollouts: environment specs, providers, and running environments."""

from behaviors.rollouts.agents.containers.compose_cli import (
    DockerCommandError,
    DockerConnection,
    DockerTls,
)
from behaviors.rollouts.agents.containers.docker import (
    DockerContainer,
    DockerEnvironment,
    DockerProvider,
)
from behaviors.rollouts.agents.containers.dockerfile import DockerfileFragment, combine_fragments
from behaviors.rollouts.agents.containers.egress import (
    DEFAULT_CODING_ALLOWED_HOSTS,
    EgressRelay,
)
from behaviors.rollouts.agents.containers.errors import (
    ContainerError,
    DockerConnectionLost,
    EnvironmentExpired,
    EnvironmentSpecError,
    ExecTimeoutError,
    ServiceStartError,
    TargetMismatchError,
    UnsupportedCapabilityError,
)
from behaviors.rollouts.agents.containers.interfaces import (
    Container,
    ContainerProvider,
    Environment,
    ExecResult,
    ExecStream,
    HostGatewayProxyPlacement,
    InContainerProxyPlacement,
    LifetimeBoundedProvider,
    ProxyPlacement,
    ServiceExit,
    running_environment,
)
from behaviors.rollouts.agents.containers.policy import ProviderPolicy
from behaviors.rollouts.agents.containers.prepared import PreparedEnvironment, StoredImage
from behaviors.rollouts.agents.containers.remote import SshTarget, ssh_docker_connection
from behaviors.rollouts.agents.containers.socket_tunnel import ReconnectPolicy
from behaviors.rollouts.agents.containers.spec import (
    BuildDefinition,
    ComposeDocument,
    EgressAllow,
    EgressFull,
    EgressPolicy,
    EnvironmentSpec,
    ServiceDefinition,
    single_service_environment,
)
from behaviors.rollouts.agents.containers.stdio_tunnel import (
    open_container_port_tunnel,
    read_dialer_script_source,
)

__all__ = [
    "BuildDefinition",
    "ComposeDocument",
    "Container",
    "ContainerError",
    "ContainerProvider",
    "DEFAULT_CODING_ALLOWED_HOSTS",
    "DockerCommandError",
    "DockerConnection",
    "DockerConnectionLost",
    "DockerContainer",
    "DockerEnvironment",
    "DockerProvider",
    "DockerTls",
    "DockerfileFragment",
    "EgressAllow",
    "EgressFull",
    "EgressPolicy",
    "EgressRelay",
    "Environment",
    "EnvironmentSpec",
    "EnvironmentExpired",
    "EnvironmentSpecError",
    "ExecResult",
    "ExecStream",
    "ExecTimeoutError",
    "HostGatewayProxyPlacement",
    "LifetimeBoundedProvider",
    "InContainerProxyPlacement",
    "PreparedEnvironment",
    "ProviderPolicy",
    "ProxyPlacement",
    "ReconnectPolicy",
    "ServiceDefinition",
    "ServiceExit",
    "ServiceStartError",
    "SshTarget",
    "StoredImage",
    "TargetMismatchError",
    "UnsupportedCapabilityError",
    "combine_fragments",
    "open_container_port_tunnel",
    "read_dialer_script_source",
    "running_environment",
    "single_service_environment",
    "ssh_docker_connection",
]
