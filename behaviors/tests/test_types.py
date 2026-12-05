"""Tests for the core chat, content, and tool types."""

import dataclasses

import pytest

from behaviors.implementations.dialects.anthropic_messages import (
    AnthropicRedactedThinking,
    AnthropicSignature,
)
from behaviors.implementations.dialects.openai_responses import OpenAIResponsesReasoning
from behaviors.types import (
    AssistantMessage,
    CacheableContentText,
    CacheableToolParam,
    CacheControl,
    ChatMessage,
    Content,
    ContentReasoning,
    ContentText,
    ContentToolUse,
    ModelCallFailure,
    ModelRequest,
    ModelResponse,
    ReasoningParams,
    SamplingParams,
    StopContentFilter,
    StopEndTurn,
    StopMaxTokens,
    StopOther,
    StopReason,
    StopRefusal,
    StopStopSequence,
    StopToolUse,
    StreamEvent,
    StreamReasoningTextDelta,
    StreamRestart,
    StreamTextDelta,
    StreamToolUseInputDelta,
    StreamToolUseStart,
    SystemMessage,
    ToolChoice,
    ToolChoiceAuto,
    ToolChoiceNone,
    ToolChoiceRequired,
    ToolChoiceTool,
    ToolMessage,
    ToolParam,
    Transcript,
    Usage,
    UserMessage,
)
from behaviors.types.content import upcast_content_reasoning_v2
from behaviors.types.streaming import (
    StreamReasoningStart,
    StreamReasoningState,
    StreamReasoningSummaryDelta,
)
from fxtr.entity_defns.dataclass_bases import ConversionError
from fxtr.entity_defns.dataclass_entity import DataclassEntity
from fxtr.entity_defns.dynamic_data import DynamicData
from fxtr.storage.memory_storage import MemoryStorage


def test_content_blocks_construct() -> None:
    text = ContentText(text="hello")
    reasoning = ContentReasoning(reasoning="thinking...", summary=None)
    summarized = ContentReasoning(
        reasoning=None,
        summary="summary",
        reasoning_state=DynamicData.from_tagged(AnthropicSignature("sig")),
    )
    # OpenAI reasoning item with encrypted_content but no summary text
    empty_summary = ContentReasoning(
        reasoning=None,
        summary=None,
        reasoning_state=DynamicData.from_tagged(OpenAIResponsesReasoning(None, "enc")),
    )
    unsigned = ContentReasoning(reasoning=None, summary="summary")
    redacted = ContentReasoning(
        reasoning=None,
        summary=None,
        redacted=True,
        reasoning_state=DynamicData.from_tagged(AnthropicRedactedThinking("0xdeadbeef")),
    )
    tool_use = ContentToolUse(
        id="tu_1", name="search", input={"query": "cats", "limit": 5}, parse_error=None
    )

    assert text.text == "hello"
    assert reasoning.reasoning == "thinking..."
    assert summarized.reasoning_state is not None
    assert summarized.reasoning_state.as_type(AnthropicSignature).signature == "sig"
    assert empty_summary.summary is None
    assert unsigned.reasoning_state is None
    assert redacted.reasoning_state is not None
    assert redacted.reasoning_state.as_type(AnthropicRedactedThinking).data == "0xdeadbeef"
    assert tool_use.input == {"query": "cats", "limit": 5}


@pytest.mark.parametrize(
    ("form", "text", "reasoning", "summary", "redacted"),
    [
        ("full", "x", "x", None, False),
        ("full", "", None, None, False),
        ("summary", "x", None, "x", False),
        ("summary", "", None, None, False),
        ("redacted", "", None, None, True),
    ],
)
def test_a_stored_v2_reasoning_block_converts_to_the_current_fields(
    form: str, text: str, reasoning: str | None, summary: str | None, redacted: bool
) -> None:
    stored = {"text": text, "form": form, "reasoning_state": None, "type": "reasoning"}

    converted = upcast_content_reasoning_v2(stored)

    assert converted == {
        "reasoning": reasoning,
        "summary": summary,
        "redacted": redacted,
        "reasoning_state": None,
        "type": "reasoning",
    }
    assert upcast_content_reasoning_v2(converted) == converted


def test_a_stored_v2_redacted_block_with_text_does_not_convert() -> None:
    with pytest.raises(ValueError, match="redacted"):
        upcast_content_reasoning_v2({"text": "x", "form": "redacted"})


@pytest.mark.parametrize(
    "stored",
    [
        {"text": "r", "summary": "s", "type": "reasoning"},
        {"text": "old", "form": "full", "reasoning": "new", "type": "reasoning"},
        {"form": "summary", "redacted": False, "type": "reasoning"},
    ],
)
def test_a_stored_block_with_v2_and_current_fields_does_not_convert(
    stored: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="also"):
        upcast_content_reasoning_v2(stored)


def test_a_stored_v2_text_that_is_not_a_string_is_kept_for_the_type_check() -> None:
    assert upcast_content_reasoning_v2({"text": 0, "form": "summary"})["summary"] == 0


def test_content_blocks_are_frozen() -> None:
    text = ContentText(text="hello")
    with pytest.raises(dataclasses.FrozenInstanceError):
        text.text = "goodbye"  # type: ignore[misc]


def test_messages_construct() -> None:
    system = SystemMessage(content=(ContentText(text="be helpful"),))
    user = UserMessage(content=(ContentText(text="hi"),))
    tool_use = ContentToolUse(id="tu_1", name="search", input={"query": "cats"}, parse_error=None)
    assistant = AssistantMessage(
        content=(
            ContentReasoning(reasoning="the user greeted me", summary=None),
            ContentText(text="hello!"),
            tool_use,
        ),
    )
    tool = ToolMessage(content=(ContentText(text="3 results"),), tool_call_id="tu_1", is_error=None)

    messages: tuple[ChatMessage, ...] = (system, user, assistant, tool)
    assert len(messages) == 4
    assert tool.tool_call_id == tool_use.id


def test_content_union_narrows() -> None:
    blocks: tuple[Content, ...] = (
        ContentText(text="a"),
        ContentReasoning(reasoning="b", summary=None),
        ContentReasoning(reasoning=None, summary="c"),
        ContentReasoning(reasoning=None, summary=None, redacted=True),
        ContentToolUse(id="tu_1", name="f", input={}, parse_error=None),
    )
    texts = [block.text for block in blocks if isinstance(block, ContentText)]
    assert texts == ["a"]


def test_value_equality() -> None:
    assert ContentText(text="x") == ContentText(text="x")
    assert UserMessage(content=(ContentText(text="x"),)) == UserMessage(
        content=(ContentText(text="x"),)
    )
    assert ContentText(text="x") != ContentText(text="y")


def test_tool_param() -> None:
    param = ToolParam(
        name="search",
        description="Search the web",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        strict=True,
        input_examples=({"query": "weather in Paris"},),
    )
    assert param.name == "search"
    assert param.strict is True
    assert param.input_examples == ({"query": "weather in Paris"},)

    no_description = ToolParam(
        name="noop",
        description=None,
        input_schema={"type": "object"},
        strict=False,
        input_examples=None,
    )
    assert no_description.description is None


@dataclasses.dataclass(frozen=True)
class RecordedExchange(DataclassEntity, fxtr_type="org.transluce.behaviors.tests.RecordedExchange"):
    request: ModelRequest
    result: ModelResponse | ModelCallFailure
    events: tuple[StreamEvent, ...]


def _messages() -> tuple[ChatMessage, ...]:
    return (
        SystemMessage(content=(CacheableContentText(text="system", cache_control=CacheControl()),)),
        UserMessage(content=(ContentText(text="search"),)),
        AssistantMessage(
            content=(
                ContentReasoning(reasoning="think", summary=None),
                ContentReasoning(
                    reasoning=None,
                    summary="summary",
                    reasoning_state=DynamicData.from_tagged(AnthropicSignature("signature")),
                ),
                ContentReasoning(
                    reasoning=None,
                    summary=None,
                    redacted=True,
                    reasoning_state=DynamicData.from_tagged(AnthropicRedactedThinking("encrypted")),
                ),
                CacheableContentText(text="answer", cache_control=CacheControl(ttl="1h")),
                ContentToolUse(
                    id="call-1",
                    name="search",
                    input={"query": "cats", "filters": [{"enabled": True, "score": 1.5}]},
                    parse_error=None,
                ),
            )
        ),
        ToolMessage(content=(ContentText(text="found"),), tool_call_id="call-1", is_error=False),
    )


@pytest.mark.anyio
async def test_nested_message_content_and_cache_controls_roundtrip() -> None:
    store = MemoryStorage()
    original = Transcript(name="example", description=None, messages=_messages())
    ref = await store.store(original)
    restored = await store.load(ref)
    assert restored == original
    assert isinstance(restored.messages[0].content[0], CacheableContentText)
    assert restored.messages[0].content[0].cache_control == CacheControl()
    assert isinstance(restored.messages[2].content[3], CacheableContentText)
    assert (await store.store(restored)).entity_id == ref.entity_id
    raw = await store.load_raw_data(ref.entity_id)
    assert isinstance(raw, dict)
    assert raw["$type"] == "org.transluce.behaviors.Transcript.v1"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "choice",
    [None, ToolChoiceAuto(), ToolChoiceNone(), ToolChoiceRequired(), ToolChoiceTool("search")],
)
async def test_exchange_request_and_stream_events_roundtrip(choice: ToolChoice | None) -> None:
    store = MemoryStorage()
    exchange = RecordedExchange(
        request=ModelRequest(
            context=_messages(),
            tools=(
                CacheableToolParam(
                    name="search",
                    description=None,
                    input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
                    strict=True,
                    input_examples=({"query": "cats", "n": 1},),
                    cache_control=CacheControl(ttl="5m"),
                ),
            ),
            tool_choice=choice,
            parallel_tool_calls=False,
            sampling=SamplingParams(
                temperature=0.5,
                reasoning=ReasoningParams(effort="high"),
                extra={"seed": 5, "nested": {"values": [True, None, 0.2]}},
            ),
        ),
        result=ModelCallFailure(
            category="rate_limited", description="wait", provider_http_status=429
        ),
        events=(
            StreamTextDelta("hello"),
            StreamReasoningTextDelta("think"),
            StreamReasoningStart(),
            StreamReasoningSummaryDelta("summary"),
            StreamReasoningState(DynamicData.from_tagged(AnthropicSignature("sig"))),
            StreamToolUseStart(index=0, id="call-1", name="search"),
            StreamToolUseInputDelta(index=0, partial_json='{"query":'),
            StreamRestart(),
        ),
    )
    restored = await store.load(await store.store(exchange))
    assert restored == exchange
    assert isinstance(restored.request.tools[0], CacheableToolParam)
    assert isinstance(restored.result, ModelCallFailure)
    assert type(restored.request.sampling.extra["seed"]) is int


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stop",
    [
        StopEndTurn(),
        StopMaxTokens(),
        StopStopSequence("</answer>"),
        StopToolUse(),
        StopRefusal("refusal", complete=None),
        StopContentFilter("RECITATION"),
        StopOther("provider_specific"),
    ],
)
async def test_model_response_stop_reason_roundtrip(stop: StopReason) -> None:
    store = MemoryStorage()
    exchange = RecordedExchange(
        request=ModelRequest(
            context=(),
            tools=(),
            tool_choice=None,
            parallel_tool_calls=None,
            sampling=SamplingParams(),
        ),
        result=ModelResponse(
            id="response-1",
            output=_messages(),
            stop_reason=stop,
            usage=Usage(
                input_tokens=10,
                cache_read_input_tokens=3,
                cache_write_input_tokens=None,
                output_tokens=7,
                reasoning_output_tokens=2,
            ),
        ),
        events=(),
    )
    restored = await store.load(await store.store(exchange))
    assert restored == exchange
    assert isinstance(restored.result, ModelResponse)
    assert type(restored.result.stop_reason) is type(stop)


@pytest.mark.anyio
@pytest.mark.parametrize("mutation", ["unknown_tag", "missing_field", "extra_field", "non_json"])
async def test_storage_rejects_invalid_nested_data(mutation: str) -> None:
    store = MemoryStorage()
    original = Transcript(name=None, description=None, messages=_messages())
    ref = await store.store(original)
    raw = await store.load_raw_data(ref.entity_id)
    assert isinstance(raw, dict)
    messages = raw["messages"]
    assert isinstance(messages, list)
    message = messages[0]
    assert isinstance(message, dict)
    if mutation == "unknown_tag":
        message["$type"] = "org.example.UnknownMessage.v1"
    elif mutation == "missing_field":
        del message["role"]
    elif mutation == "extra_field":
        message["extra"] = "unexpected"
    else:
        raw["metadata"] = {"bytes": b"not JSON"}
    invalid = await store.store_raw_data(raw)
    with pytest.raises(ConversionError):
        await store.load(invalid, as_type=Transcript)
