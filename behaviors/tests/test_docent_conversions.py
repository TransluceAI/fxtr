"""Tests for the conversions from behaviors' records to Docent's data models."""

import pytest
from docent.data_models.chat import AssistantMessage as DocentAssistantMessage
from docent.data_models.chat import ToolMessage as DocentToolMessage

from behaviors.implementations.dialects.anthropic_messages import (
    AnthropicRedactedThinking,
    AnthropicSignature,
)
from behaviors.implementations.docent import to_docent_agent_run, to_docent_message
from behaviors.types import (
    AgentRun,
    AssistantMessage,
    CacheableContentText,
    CacheControl,
    ContentReasoning,
    ContentText,
    ContentToolUse,
    ToolMessage,
    Transcript,
    TranscriptGroup,
    UserMessage,
)
from fxtr.entity_defns.dynamic_data import DynamicData
from fxtr.storage.memory_storage import MemoryStorage


def test_to_docent_message_maps_tool_use_and_errors() -> None:
    assistant = AssistantMessage(
        content=(
            ContentText(text="calling a tool"),
            ContentToolUse(id="tu_1", name="search", input={"q": "cats"}, parse_error=None),
        )
    )
    docent_assistant = to_docent_message(assistant)
    assert isinstance(docent_assistant, DocentAssistantMessage)
    assert docent_assistant.tool_calls is not None
    assert docent_assistant.tool_calls[0].function == "search"
    assert docent_assistant.tool_calls[0].arguments == {"q": "cats"}

    tool = ToolMessage(content=(ContentText(text="boom"),), tool_call_id="tu_1", is_error=True)
    docent_tool = to_docent_message(tool)
    assert isinstance(docent_tool, DocentToolMessage)
    assert docent_tool.error == {"is_error": True}


def test_to_docent_message_preserves_cacheable_text_and_reasoning_variants() -> None:
    message = AssistantMessage(
        content=(
            CacheableContentText(text="answer", cache_control=CacheControl(ttl="5m")),
            ContentReasoning(reasoning="reasoning", summary=None),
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
        )
    )
    converted = to_docent_message(message)
    assert isinstance(converted, DocentAssistantMessage)
    assert isinstance(converted.content, list)
    assert [block.model_dump(exclude_none=True) for block in converted.content] == [
        {"type": "text", "text": "answer"},
        {"type": "reasoning", "reasoning": "reasoning", "redacted": False},
        {
            "type": "reasoning",
            "reasoning": "",
            "summary": "summary",
            "signature": "signature",
            "redacted": False,
        },
        {"type": "reasoning", "reasoning": "", "redacted": True},
    ]


@pytest.mark.anyio
async def test_stored_tree_converts_with_group_hierarchy_and_metadata() -> None:
    leaf = Transcript(
        name="leaf",
        description="nested conversation",
        messages=(
            UserMessage(content=(CacheableContentText(text="question", cache_control=None),)),
        ),
        metadata={"scores": [1, 0.5, None, True]},
    )
    inner = TranscriptGroup(
        name="inner", description=None, transcripts=(leaf,), groups=(), metadata={"level": 2}
    )
    outer = TranscriptGroup(
        name="outer", description=None, transcripts=(), groups=(inner,), metadata={"level": 1}
    )
    run = AgentRun(
        name="run",
        description="stored tree",
        transcripts=(),
        groups=(outer,),
        metadata={"ok": True},
    )
    store = MemoryStorage()
    restored = await store.load(await store.store(run))
    converted = to_docent_agent_run(restored)

    assert converted.name == "run"
    assert converted.description == "stored tree"
    assert converted.metadata == {"ok": True}
    assert converted.transcript_groups is not None
    groups = {group.name: group for group in converted.transcript_groups}
    assert groups["outer"].parent_transcript_group_id is None
    assert groups["inner"].parent_transcript_group_id == groups["outer"].id
    assert all(group.agent_run_id == converted.id for group in groups.values())
    assert groups["inner"].metadata == {"level": 2}
    assert len(converted.transcripts) == 1
    transcript = converted.transcripts[0]
    assert transcript.transcript_group_id == groups["inner"].id
    assert transcript.name == "leaf"
    assert transcript.metadata == {"scores": [1, 0.5, None, True]}
    assert transcript.messages[0].content == "question"
