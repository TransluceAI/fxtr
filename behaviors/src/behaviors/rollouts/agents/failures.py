"""Why an agent run aborted: the failure kinds, and the base class our own exceptions share.

`AgentRunFailureKind` is why a run aborted, which is what a caller tallies and retries on. It is a
different vocabulary from the error a harness reports about one of its own turns: an infra error
a harness reports becomes a run failure kind, but our own failures are never reported as a
harness's turn error.

The code that raises a failure names its kind, where the cause is known: containers, the proxy and
harnesses raise `ClassifiedError` subclasses. A run failure is never inferred from message text; an
exception without a kind becomes `UNCLASSIFIED`, which marks a raise site still to be classified.

Each kind has a source (what failed) and a default retryability (whether rerunning the same inputs
could succeed). Provider rejections that rerunning will not fix (an invalid key, a context the
model cannot hold, a request it refuses) are not retryable. Where the runner cannot tell
(`UNCLASSIFIED`, `HARNESS_REPORTED_ERROR`, a request gap or a retry storm) retryability is
unknown, None, rather than a guess.
"""

from enum import Enum
from typing import ClassVar

from behaviors.types.failure import FailureCategory


class FailureSource(Enum):
    """What failed: the component a failure kind is attributed to."""

    CONFIGURATION = "configuration"
    ENVIRONMENT = "environment"
    PROXY = "proxy"
    PROVIDER = "provider"
    HARNESS = "harness"
    CHANNEL = "channel"
    LIVENESS = "liveness"
    COLLECTION = "collection"
    CALLER = "caller"
    UNKNOWN = "unknown"


class AgentRunFailureKind(Enum):
    """Why a run aborted. See the module docstring, and `source` and `retryable`."""

    # Configuration: rerunning the same inputs fails the same way.
    SPEC_REFUSED = "spec_refused"
    HARNESS_NOT_INSTALLED = "harness_not_installed"
    INVALID_ARGUMENT = "invalid_argument"
    # The environment's containers and services.
    IMAGE_BUILD_FAILED = "image_build_failed"
    SERVICE_START_FAILED = "service_start_failed"
    SERVICE_EXITED = "service_exited"
    EGRESS_SIDECAR_EXITED = "egress_sidecar_exited"
    CONTAINER_COMMAND_FAILED = "container_command_failed"
    CONTAINER_TIMEOUT = "container_timeout"
    ENVIRONMENT_EXPIRED = "environment_expired"
    # The capture proxy and its translation layer.
    PROXY_START_FAILED = "proxy_start_failed"
    PROXY_CHANNEL_LOST = "proxy_channel_lost"
    TRANSLATION_FAILED = "translation_failed"
    TRANSLATION_DEFECT_HALTED = "translation_defect_halted"
    # The subject model's provider, established by a failed model call the proxy recorded.
    PROVIDER_RATE_LIMITED = "provider_rate_limited"
    PROVIDER_OVERLOADED = "provider_overloaded"
    PROVIDER_SERVER_ERROR = "provider_server_error"
    PROVIDER_CONTEXT_EXCEEDED = "provider_context_exceeded"
    PROVIDER_AUTHENTICATION = "provider_authentication"
    PROVIDER_INVALID_REQUEST = "provider_invalid_request"
    PROVIDER_CONTENT_FILTERED = "provider_content_filtered"
    # The harness process and its protocol.
    HARNESS_START_FAILED = "harness_start_failed"
    HARNESS_EXITED = "harness_exited"
    HARNESS_PROTOCOL_ERROR = "harness_protocol_error"
    HARNESS_REQUEST_FAILED = "harness_request_failed"
    # The harness reported an infra error that no failed model call accounts for.
    HARNESS_REPORTED_ERROR = "harness_reported_error"
    # Our exec channel to the harness process broke; whether the process lived is in the evidence.
    CHANNEL_LOST = "channel_lost"
    # The run's liveness limits.
    HARNESS_START_TIMEOUT = "harness_start_timeout"
    MODEL_STREAM_STALLED = "model_stream_stalled"
    REQUEST_GAP_TIMEOUT = "request_gap_timeout"
    RETRY_STORM = "retry_storm"
    TURN_ABSOLUTE_TIMEOUT = "turn_absolute_timeout"
    # Gathering what the run left behind.
    COLLECTION_HOOK_FAILED = "collection_hook_failed"
    TRANSCRIPT_COLLECTION_FAILED = "transcript_collection_failed"
    # Code the caller passed in.
    USER_SIMULATOR_FAILED = "user_simulator_failed"
    EVENT_CALLBACK_FAILED = "event_callback_failed"
    UNCLASSIFIED = "unclassified"

    @property
    def source(self) -> FailureSource:
        return _SOURCES[self]

    @property
    def retryable(self) -> bool | None:
        """The default for `AgentRunFailure.retryable` (None: unknown); a raise site may override
        it."""
        if self in _RETRYABILITY_UNKNOWN:
            return None
        return self not in _NOT_RETRYABLE


_K = AgentRunFailureKind

_SOURCES: dict[AgentRunFailureKind, FailureSource] = {
    kind: source
    for source, kinds in {
        FailureSource.CONFIGURATION: (
            _K.SPEC_REFUSED,
            _K.HARNESS_NOT_INSTALLED,
            _K.INVALID_ARGUMENT,
        ),
        FailureSource.ENVIRONMENT: (
            _K.IMAGE_BUILD_FAILED,
            _K.SERVICE_START_FAILED,
            _K.SERVICE_EXITED,
            _K.EGRESS_SIDECAR_EXITED,
            _K.CONTAINER_COMMAND_FAILED,
            _K.CONTAINER_TIMEOUT,
            _K.ENVIRONMENT_EXPIRED,
        ),
        FailureSource.PROXY: (
            _K.PROXY_START_FAILED,
            _K.PROXY_CHANNEL_LOST,
            _K.TRANSLATION_FAILED,
            _K.TRANSLATION_DEFECT_HALTED,
        ),
        FailureSource.PROVIDER: (
            _K.PROVIDER_RATE_LIMITED,
            _K.PROVIDER_OVERLOADED,
            _K.PROVIDER_SERVER_ERROR,
            _K.PROVIDER_CONTEXT_EXCEEDED,
            _K.PROVIDER_AUTHENTICATION,
            _K.PROVIDER_INVALID_REQUEST,
            _K.PROVIDER_CONTENT_FILTERED,
        ),
        FailureSource.HARNESS: (
            _K.HARNESS_START_FAILED,
            _K.HARNESS_EXITED,
            _K.HARNESS_PROTOCOL_ERROR,
            _K.HARNESS_REQUEST_FAILED,
            _K.HARNESS_REPORTED_ERROR,
        ),
        FailureSource.CHANNEL: (_K.CHANNEL_LOST,),
        FailureSource.LIVENESS: (
            _K.HARNESS_START_TIMEOUT,
            _K.MODEL_STREAM_STALLED,
            _K.REQUEST_GAP_TIMEOUT,
            _K.RETRY_STORM,
            _K.TURN_ABSOLUTE_TIMEOUT,
        ),
        FailureSource.COLLECTION: (_K.COLLECTION_HOOK_FAILED, _K.TRANSCRIPT_COLLECTION_FAILED),
        FailureSource.CALLER: (_K.USER_SIMULATOR_FAILED, _K.EVENT_CALLBACK_FAILED),
        FailureSource.UNKNOWN: (_K.UNCLASSIFIED,),
    }.items()
    for kind in kinds
}

_NOT_RETRYABLE = frozenset(
    {
        _K.SPEC_REFUSED,
        _K.HARNESS_NOT_INSTALLED,
        _K.INVALID_ARGUMENT,
        _K.ENVIRONMENT_EXPIRED,
        _K.PROVIDER_CONTEXT_EXCEEDED,
        _K.PROVIDER_AUTHENTICATION,
        _K.PROVIDER_INVALID_REQUEST,
        _K.PROVIDER_CONTENT_FILTERED,
        _K.USER_SIMULATOR_FAILED,
        _K.EVENT_CALLBACK_FAILED,
    }
)

# A gap or a retry storm may be the agent's own doing (a tool that hangs, a task that needs longer
# than the limit) as much as the infrastructure's.
_RETRYABILITY_UNKNOWN = frozenset(
    {_K.UNCLASSIFIED, _K.HARNESS_REPORTED_ERROR, _K.REQUEST_GAP_TIMEOUT, _K.RETRY_STORM}
)

_PROVIDER_KINDS: dict[FailureCategory, AgentRunFailureKind] = {
    "rate_limited": _K.PROVIDER_RATE_LIMITED,
    "overloaded": _K.PROVIDER_OVERLOADED,
    "server_error": _K.PROVIDER_SERVER_ERROR,
    "context_length": _K.PROVIDER_CONTEXT_EXCEEDED,
    "authentication": _K.PROVIDER_AUTHENTICATION,
    "invalid_request": _K.PROVIDER_INVALID_REQUEST,
    "content_filter": _K.PROVIDER_CONTENT_FILTERED,
    # Decided before sending: this provider cannot take the request without a change in meaning,
    # which the call's adaptation policy refused. Rerunning fails the same way, as a rejected
    # request does.
    "adaptation_refused": _K.PROVIDER_INVALID_REQUEST,
}


def provider_failure_kind(category: FailureCategory) -> AgentRunFailureKind:
    """The run failure kind for a failed model call's category."""
    return _PROVIDER_KINDS[category]


class ClassifiedError(Exception):
    """An exception raised with its run failure kind and whatever evidence the raise site has.

    A subclass with one natural kind sets `default_kind`; otherwise `kind` must be given.

    Attributes:
        kind: Why the run would abort, if this exception ends it.
        retryable: The kind's default unless the raise site knows better; None when unknown.
        exit_code: The exit code of the process whose death this reports, when that process's
            own code is known; never the exec client's.
        exec_client_exit_code: The exit code of our exec client to that process, when known: the
            same as `exit_code` when the process ended first, something else (255 for a lost
            daemon connection) when the channel did.
        stderr_tail: The end of that process's stderr.
        limit_s: The limit that fired, for a timeout.
    """

    default_kind: ClassVar[AgentRunFailureKind | None] = None

    def __init__(
        self,
        message: str,
        *,
        kind: AgentRunFailureKind | None = None,
        retryable: bool | None = None,
        exit_code: int | None = None,
        exec_client_exit_code: int | None = None,
        stderr_tail: str | None = None,
        limit_s: float | None = None,
    ) -> None:
        super().__init__(message)
        resolved = kind if kind is not None else self.default_kind
        if resolved is None:
            raise TypeError(f"{type(self).__name__} needs a failure kind")
        self.kind = resolved
        self.retryable = resolved.retryable if retryable is None else retryable
        self.exit_code = exit_code
        self.exec_client_exit_code = exec_client_exit_code
        self.stderr_tail = stderr_tail
        self.limit_s = limit_s
