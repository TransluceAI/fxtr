"""Watching a model's reply, and a chat rollout, while they stream.

:class:`StreamedReply` folds the stream events of one model call into the reply so far: one
partial assistant message whose content is the stream so far. A reasoning start opens a reasoning
block; a delta of reasoning or of its summary extends the last block if it is reasoning without
state yet, or else opens one; a reasoning state completes the last such block, or else is a
block of its own with no text; a text delta extends the last block if it is text, or starts one; a
tool call is a partial ``ContentToolUse`` whose ``input`` is set once its streamed JSON parses as
an object. A ``StreamRestart`` discards the reply, leaving none until the retried reply's first
delta. A delta carrying nothing to assemble (a ``StreamKeepalive``, or one this does not know)
changes nothing, so a model that has not begun its reply shows as not having begun. Both
:class:`ChatRolloutPreview` and ``judge`` (:mod:`behaviors.judging.judge`) use it.

:class:`ChatRolloutPreview` is a ``run_chat_rollout`` event callback that keeps a
``Partial[ChatRollout]`` of the rollout so far (see :mod:`fxtr.entity_defns.partial`) and, after
each event that changes it, tells a publish function, typically a step's ``ctx.preview``. It
publishes a function building the rollout so far rather than the rollout itself, so a step's
preview is built only when the host writes it, a few times a second, not on every streamed
token::

    rollout = await run_chat_rollout(
        model, policy, event_callback=ChatRolloutPreview(context.preview)
    )

The partial rollout holds every finished context and model turn, and while the model is
generating (with a streaming session) a partial last model turn: the :class:`StreamedReply` so
far. The finished turn replaces a turn in flight when it arrives.
``status`` and ``end`` are ``None`` until the rollout ends (``RolloutEndEvent``), then what the
returned rollout carries, so a reader can tell a rollout that has ended from one waiting on its
next turn; an end discards a turn in flight too, as a rollout that ends on a recorded failure has
no reply for its last context turn. ``initialization`` stays ``None``, since the rollout reports
it only on its result.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable

from behaviors.rollouts.chat import (
    ChatRolloutEvent,
    ContextTurnEvent,
    ModelStreamEvent,
    ModelTurnEvent,
    RolloutEndEvent,
)
from behaviors.types.content import ContentReasoning, ContentText, ContentToolUse
from behaviors.types.message import AssistantMessage
from behaviors.types.rollout import ChatRollout, ContextTurn, EndRollout, ModelTurn, RolloutStatus
from behaviors.types.streaming import (
    StreamEvent,
    StreamReasoningStart,
    StreamReasoningState,
    StreamReasoningSummaryDelta,
    StreamReasoningTextDelta,
    StreamRestart,
    StreamTextDelta,
    StreamToolUseInputDelta,
    StreamToolUseStart,
)
from fxtr.entity_defns.partial import Partial


@dataclasses.dataclass
class _ToolCall:
    """A tool call being streamed: its start, and its JSON input so far."""

    id: str
    name: str
    json: str = ""

    def block(self) -> Partial[ContentToolUse]:
        try:
            parsed = json.loads(self.json) if self.json else None
        except json.JSONDecodeError:
            parsed = None
        if not isinstance(parsed, dict):
            return Partial(ContentToolUse, id=self.id, name=self.name)
        return Partial(ContentToolUse, id=self.id, name=self.name, input=parsed, parse_error=None)


type _Block = ContentText | ContentReasoning | _ToolCall


class StreamedReply:
    """The reply of one model call while it streams (see the module docstring).

    Give each stream event of the call to :meth:`apply`. Read the reply so far from
    :attr:`message`.
    """

    def __init__(self) -> None:
        self._blocks: list[_Block] | None = None
        self._tool_calls: dict[int, _ToolCall] = {}

    @property
    def message(self) -> Partial[AssistantMessage] | None:
        """The reply so far. None before the first delta, and after a restart."""
        if self._blocks is None:
            return None
        content = tuple(
            block.block() if isinstance(block, _ToolCall) else block for block in self._blocks
        )
        return Partial(AssistantMessage, content=content)

    def apply(self, delta: StreamEvent) -> bool:
        """Fold one stream event into the reply.

        The first delta that carries content starts the reply. A restart discards the reply.

        Returns:
            Whether the reply changed. A delta that carries nothing to assemble (a keepalive, or
            a kind this does not know) changes nothing. A restart changes the reply only if
            there was one.
        """
        if isinstance(delta, StreamRestart):
            discarded = self._blocks is not None
            self._blocks = None
            self._tool_calls = {}
            return discarded
        blocks = self._blocks if self._blocks is not None else []
        last = blocks[-1] if blocks else None
        match delta:
            case StreamTextDelta(text=text):
                if isinstance(last, ContentText):
                    blocks[-1] = ContentText(text=last.text + text)
                else:
                    blocks.append(ContentText(text=text))
            case StreamReasoningStart(redacted=redacted):
                blocks.append(ContentReasoning(reasoning=None, summary=None, redacted=redacted))
            case StreamReasoningTextDelta(text=text) | StreamReasoningSummaryDelta(text=text):
                if not text:
                    return False
                if not (isinstance(last, ContentReasoning) and last.reasoning_state is None):
                    last = ContentReasoning(reasoning=None, summary=None)
                    blocks.append(last)
                # A block that has text is not redacted.
                if isinstance(delta, StreamReasoningTextDelta):
                    last = dataclasses.replace(
                        last, reasoning=(last.reasoning or "") + text, redacted=False
                    )
                else:
                    last = dataclasses.replace(
                        last, summary=(last.summary or "") + text, redacted=False
                    )
                blocks[-1] = last
            case StreamReasoningState(state=state):
                if isinstance(last, ContentReasoning) and last.reasoning_state is None:
                    blocks[-1] = dataclasses.replace(last, reasoning_state=state)
                else:
                    blocks.append(
                        ContentReasoning(reasoning=None, summary=None, reasoning_state=state)
                    )
            case StreamToolUseStart(index=index, id=call_id, name=name):
                call = _ToolCall(id=call_id, name=name)
                self._tool_calls[index] = call
                blocks.append(call)
            case StreamToolUseInputDelta(index=index, partial_json=fragment):
                call = self._tool_calls.get(index)
                if call is None:
                    return False
                call.json += fragment
            case _:
                return False
        self._blocks = blocks
        return True


class ChatRolloutPreview:
    """A ``run_chat_rollout`` event callback keeping the rollout so far (see the module docstring).

    Args:
        publish: Called after every event that changes the rollout, with a function returning
            the rollout so far (:attr:`value`) whenever it is called, e.g. a step's
            ``ctx.preview``; ``None`` to only keep it, for reading :attr:`value`.
    """

    def __init__(
        self, publish: Callable[[Callable[[], Partial[ChatRollout]]], object] | None = None
    ) -> None:
        self._publish = publish
        self._context_turns: list[ContextTurn] = []
        self._model_turns: list[ModelTurn] = []
        self._reply = StreamedReply()
        self._status: RolloutStatus | None = None
        self._end: EndRollout | None = None

    @property
    def value(self) -> Partial[ChatRollout]:
        """The rollout so far."""
        model_turns: tuple[ModelTurn | Partial[ModelTurn], ...] = tuple(self._model_turns)
        message = self._reply.message
        if message is not None:
            model_turns += (Partial(ModelTurn, messages=(message,)),)
        return Partial(
            ChatRollout,
            context_turns=tuple(self._context_turns),
            model_turns=model_turns,
            status=self._status,
            end=self._end,
        )

    async def __call__(self, event: ChatRolloutEvent) -> None:
        match event:
            case ContextTurnEvent(turn=turn):
                self._context_turns.append(turn)
                self._reply = StreamedReply()
            case ModelTurnEvent(turn=turn):
                self._model_turns.append(turn)
                self._reply = StreamedReply()
            case ModelStreamEvent(event=delta):
                if not self._reply.apply(delta):
                    return
            case RolloutEndEvent(status=status, end=end):
                self._status = status
                self._end = end
                self._reply = StreamedReply()
        if self._publish is not None:
            self._publish(self._current)

    def _current(self) -> Partial[ChatRollout]:
        return self.value
