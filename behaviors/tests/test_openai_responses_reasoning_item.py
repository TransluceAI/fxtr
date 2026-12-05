"""A reasoning item that holds a summary, the model's own reasoning, state, or any mix of them:
what the OpenAI Responses codec stores for it, and what the codec sends back."""

import itertools
import json
from typing import Any

import pytest

from behaviors.implementations.dialects.openai_responses import (
    OpenAIResponsesCodec,
    OpenAIResponsesReasoning,
)
from behaviors.types.content import ContentReasoning, ContentText
from behaviors.types.message import AssistantMessage, UserMessage
from behaviors.types.response import ModelRequest, ModelResponse, SamplingParams
from fxtr.entity_defns.dynamic_data import DynamicData

_CODEC = OpenAIResponsesCodec()
_SUMMARY = [{"type": "summary_text", "text": "the summary"}]
_LITERAL = [{"type": "reasoning_text", "text": "the literal reasoning"}]
_STATE = DynamicData.from_tagged(OpenAIResponsesReasoning(id="rs_1", encrypted_content="enc"))


def _item(*, summary: bool, literal: bool, state: bool) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": "reasoning",
        "id": "rs_1",
        "summary": _SUMMARY if summary else [],
    }
    if literal:
        item["content"] = _LITERAL
    if state:
        item["encrypted_content"] = "enc"
    return item


def _expected(*, summary: bool, literal: bool, state: bool) -> ContentReasoning:
    return ContentReasoning(
        reasoning="the literal reasoning" if literal else None,
        summary="the summary" if summary else None,
        reasoning_state=_STATE if state else None,
    )


def _response_body(item: dict[str, Any]) -> dict[str, Any]:
    message = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "answer", "annotations": []}],
    }
    return {"id": "resp_1", "object": "response", "status": "completed", "output": [item, message]}


def _request(*content: ContentReasoning | ContentText) -> ModelRequest:
    return ModelRequest(
        context=(
            UserMessage(content=(ContentText(text="hi"),)),
            AssistantMessage(content=content),
            UserMessage(content=(ContentText(text="more"),)),
        ),
        tools=(),
        tool_choice=None,
        parallel_tool_calls=None,
        sampling=SamplingParams(),
    )


def _sent_reasoning(request: ModelRequest) -> list[dict[str, Any]]:
    adapted = _CODEC.adapt_request("test-model", request).request
    body = _CODEC.encode_request("test-model", adapted, streaming=False).body
    return [item for item in body["input"] if item.get("type") == "reasoning"]  # type: ignore[union-attr]


_MIXES = [
    dict(zip(("summary", "literal", "state"), mix, strict=True))
    for mix in itertools.product((False, True), repeat=3)
]


@pytest.mark.parametrize("mix", _MIXES)
def test_response_item_is_one_block_with_every_text(mix: dict[str, bool]) -> None:
    result = _CODEC.decode_response(json.dumps(_response_body(_item(**mix))).encode())
    assert isinstance(result, ModelResponse)
    assert result.output[0].content[0] == _expected(**mix)


@pytest.mark.parametrize("mix", _MIXES)
def test_block_is_sent_back_with_the_texts_and_state_it_came_with(mix: dict[str, bool]) -> None:
    block = _expected(**mix)
    sent = _sent_reasoning(_request(block, ContentText(text="answer")))
    if not mix["literal"] and not mix["state"]:
        # A summary, or nothing, with no state: the API has no form for it.
        assert sent == []
        return
    (item,) = sent
    assert item.get("content", []) == (_LITERAL if mix["literal"] else [])
    assert item["summary"] == (_SUMMARY if mix["summary"] else [])
    assert item.get("encrypted_content") == ("enc" if mix["state"] else None)
    assert item["id"] == ("rs_1" if mix["state"] else "rs_behaviors0")


@pytest.mark.parametrize("mix", _MIXES)
def test_request_item_decodes_to_the_block_a_response_item_gives(mix: dict[str, bool]) -> None:
    body = {"model": "m", "input": [{"role": "user", "content": "hi"}, _item(**mix)]}
    decoded = _CODEC.decode_request("/v1/responses", (), json.dumps(body).encode())
    blocks = [
        block
        for message in decoded.request.context
        for block in message.content
        if isinstance(block, ContentReasoning)
    ]
    if not mix["literal"] and not mix["state"]:
        assert blocks == []
        assert [loss.code for loss in decoded.decode_losses] == ["unsigned_reasoning"]
        return
    assert blocks == [_expected(**mix)]
    assert decoded.decode_losses == ()
