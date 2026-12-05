"""Exception types shared by the container layer.

Each carries the run failure kind it amounts to (see `behaviors.rollouts.agents.failures`): a
plain `ContainerError` is a container command that failed, and a raise site with a more specific
cause (an image build, a timeout) passes its kind.
"""

from behaviors.rollouts.agents.failures import AgentRunFailureKind, ClassifiedError


def only_exception(group: BaseExceptionGroup[BaseException]) -> BaseException | None:
    """The one exception `group` holds, through nested groups of one, or None if it holds more.

    A context manager that runs its tasks in a task group around its block uses this to raise
    the block's own error (or a single task's) as itself, since the task group would otherwise
    deliver it inside a group and an `except ContainerError` around the block would miss it.
    """
    while len(group.exceptions) == 1:
        inner = group.exceptions[0]
        if not isinstance(inner, BaseExceptionGroup):
            return inner
        group = inner
    return None


class ContainerError(ClassifiedError):
    """Base class for container provider failures."""

    default_kind = AgentRunFailureKind.CONTAINER_COMMAND_FAILED


class UnsupportedCapabilityError(ContainerError):
    """Raised when a provider cannot enforce something an environment spec asks for."""

    default_kind = AgentRunFailureKind.SPEC_REFUSED


class ExecTimeoutError(ContainerError):
    """Raised when `Container.exec` exceeds its time budget."""

    default_kind = AgentRunFailureKind.CONTAINER_TIMEOUT


class EnvironmentExpired(ContainerError):
    """The environment reached the end of the lifetime its provider allows: the block using it was
    cancelled and the environment torn down. Rerunning with the same lifetime would likely expire
    again."""

    default_kind = AgentRunFailureKind.ENVIRONMENT_EXPIRED


class EnvironmentSpecError(ContainerError):
    """An environment spec failed validation, or a provider's policy refused it.

    Raised at `EnvironmentSpec` construction for lint failures and at provider admission for
    requests the provider's policy does not grant. Rerunning cannot fix either.
    """

    default_kind = AgentRunFailureKind.SPEC_REFUSED


class DockerConnectionLost(ContainerError):
    """The connection to a remote Docker daemon broke.

    Raised by every command and stream that was using the lost generation of the connection (one
    tunnel process), and by later calls once the connection cannot be re-established. The
    daemon and its containers may well still be running; what was lost is the driver's channel to
    them.

    Attributes:
        target: Describes the far end (e.g. `user@host:/var/run/docker.sock`).
        generation: The tunnel generation that was lost, or None when no generation could be
            established at all.
        permanent: True when the connection will not be re-established (budget exhausted, the far
            end is no longer the expected target, or the connection was closed).
    """

    def __init__(
        self, target: str, generation: int | None, reason: str, *, permanent: bool = False
    ) -> None:
        which = f" (generation {generation})" if generation is not None else ""
        super().__init__(f"connection to {target}{which} lost: {reason}")
        self.target = target
        self.generation = generation
        self.permanent = permanent


class TargetMismatchError(ContainerError):
    """A (re)connection reached something other than the expected Docker daemon."""


class ServiceStartError(ContainerError):
    """A service of an environment failed to start, or exited or became unhealthy during startup.

    Attributes:
        service: The author's name for the service the failure is attributed to, or None when
            it cannot be pinned on one service (several were still starting at the deadline).
    """

    default_kind = AgentRunFailureKind.SERVICE_START_FAILED

    def __init__(self, service: str | None, message: str) -> None:
        super().__init__(message if service is None else f"service {service!r}: {message}")
        self.service = service
