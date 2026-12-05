"""The run failure vocabulary: every kind is attributed, and every model-call category maps."""

from typing import get_args

import pytest

from behaviors.rollouts.agents.failures import (
    AgentRunFailureKind,
    ClassifiedError,
    FailureSource,
    provider_failure_kind,
)
from behaviors.types.failure import FailureCategory


@pytest.mark.parametrize("kind", list(AgentRunFailureKind))
def test_every_kind_has_a_source(kind: AgentRunFailureKind) -> None:
    assert isinstance(kind.source, FailureSource)


@pytest.mark.parametrize("category", get_args(FailureCategory.__value__))
def test_every_model_call_category_is_a_provider_kind(category: FailureCategory) -> None:
    assert provider_failure_kind(category).source is FailureSource.PROVIDER


def test_a_classified_error_defaults_retryable_from_its_kind_unless_told_otherwise() -> None:
    assert ClassifiedError("x", kind=AgentRunFailureKind.PROVIDER_AUTHENTICATION).retryable is False
    assert ClassifiedError("x", kind=AgentRunFailureKind.CHANNEL_LOST).retryable is True
    overridden = ClassifiedError("x", kind=AgentRunFailureKind.CHANNEL_LOST, retryable=False)
    assert overridden.retryable is False


def test_a_classified_error_needs_a_kind() -> None:
    with pytest.raises(TypeError):
        ClassifiedError("x")
