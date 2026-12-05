"""How reasoning crosses a harness that does not speak the reasoning's own dialect.

A harness echoes reasoning back only through its dialect's opaque slot: an Anthropic `thinking`
block's `signature`, a Responses `reasoning` item's `encrypted_content`, a Gemini part's
`thoughtSignature`. A harness-side codec fills that slot in one of two ways:

- **Raw**, when the block's state is the dialect's own (an `AnthropicSignature` in a thinking
  block): the slot holds exactly what the provider issued, so the harness can resume its session
  directly against the provider.
- **Enveloped**, otherwise: the slot holds the block's state and what the dialect's own fields
  cannot show of the block, recognizably wrapped. That covers another provider's state, a
  payload type of another codebase, and reasoning with no state at all (the model's own
  reasoning, or a summary that came unsigned), which the harness would otherwise have no way to
  carry.

Decoding an echo inverts that: an enveloped value is unwrapped, and anything else is the dialect's
own state. That rule is what tells an Anthropic signature from an OpenAI payload with no item id,
which look alike: a foreign state never crosses a harness unwrapped.

In a string slot (`envelope_text`) the envelope holds one block: `behaviors-reasoning-v2:`
followed by unpadded URL-safe base64 of the UTF-8 JSON
`{"field_text_kind": "reasoning" | "summary", "enveloped_text": <string> | null,
"redacted": <bool>, "reasoning_state": <tagged JSON> | null}`, keys sorted, no whitespace. The
dialect has one text field beside the slot, which holds one of the block's two texts.
`field_text_kind` says which text that is, and `enveloped_text` is the block's other text, if the
block has both.

A Gemini `thoughtSignature` is different on three counts. It is a bytes field carried as base64,
which clients decode and re-encode in either alphabet (google-genai for Python echoes it
URL-safe). Gemini carries one signature per model response, and the harnesses rebuild their
history to match: Antigravity CLI merges a response's thought text into one part and
concatenates its signatures' bytes onto one part, and Gemini CLI leaves thought parts out. So a
Gemini response's reasoning travels in bundles (`envelope_bytes`) holding each block's text and
position, and the bytes are self-delimiting so that concatenated bundles still read: per bundle,
the prefix, the body's length in ASCII decimal and `:`, then the body,
`{"blocks": [{"at", "reasoning", "summary", "redacted", "reasoning_state"}, ...]}`; all of it
standard base64. A bundle is recognized by its decoded bytes, never its base64 text
(`read_bundles`).

A value with the prefix of another envelope version (`behaviors-reasoning-v1:`) is an envelope
that cannot be read, never the dialect's own state.

The envelope reads a state's JSON and its `$type` tag, never its fields: only the codec that owns
a payload type decodes it (`behaviors.implementations.dialects.codec_utils.own_reasoning_state`).
"""

import base64
import binascii
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, cast

from behaviors.types.adaptation import ResponseLoss
from behaviors.types.content import ContentReasoning
from behaviors.types.json import JSONObject
from behaviors.types.message import AssistantMessage, ChatMessage
from fxtr.core.entity_data import thaw_fxtr_data
from fxtr.entity_defns.dataclass_bases import TaggedDataclass
from fxtr.entity_defns.dynamic_data import DynamicData

logger = logging.getLogger(__name__)

# Every version of the envelope starts with this, so an envelope of another version is known for
# an envelope and is not taken for a provider's own state.
_ANY_VERSION_PREFIX = "behaviors-reasoning-v"
ENVELOPE_PREFIX = f"{_ANY_VERSION_PREFIX}2:"
_ENVELOPE_PREFIX_BYTES = ENVELOPE_PREFIX.encode("ascii")
_ANY_VERSION_PREFIX_BYTES = _ANY_VERSION_PREFIX.encode("ascii")

ReasoningTextKind = Literal["reasoning", "summary"]
"""Which of a reasoning block's two texts: its `reasoning` or its `summary`."""

_warned_non_json: set[str] = set()


def split_for_one_text_field(block: ContentReasoning) -> tuple[ReasoningTextKind, str, str | None]:
    """The texts of `block`, split for a dialect that has one text field for reasoning.

    The field holds the model's own reasoning when the block has it, and the summary otherwise.
    An envelope holds the block's other text.

    Returns:
        Which text the field holds, that text (empty when the block has neither), and the
        text for the envelope (None unless the block has both).
    """
    if block.reasoning is not None:
        return "reasoning", block.reasoning, block.summary
    return "summary", block.summary or "", None


@dataclass(frozen=True)
class EchoedReasoning:
    """What a harness's opaque slot held.

    Attributes:
        field_text_kind: Which of the block's texts the dialect's text field holds, when the
            slot recorded it (an envelope). None when the slot held the dialect's own state, or
            an envelope that could not be read: the dialect's own block type then decides.
        state: The block's state, or None if it had none.
        enveloped_text: The block's other text, when an envelope held one.
        redacted: Whether an envelope recorded that the block is redacted.
    """

    field_text_kind: ReasoningTextKind | None
    state: DynamicData | None
    enveloped_text: str | None = None
    redacted: bool = False

    def to_block(self, field_text: str) -> ContentReasoning:
        """The block that an envelope recorded.

        Args:
            field_text: The text in the dialect's text field. An empty string is no text. It is
                not used for a redacted block, which has no text.

        Raises:
            ValueError: If the slot held no envelope that could be read (`field_text_kind` is
                None). The slot then does not say what the text in the field is.
        """
        if self.field_text_kind is None:
            raise ValueError("the slot held no envelope, so it does not say what the text is")
        if self.redacted:
            return ContentReasoning(
                reasoning=None, summary=None, redacted=True, reasoning_state=self.state
            )
        if self.field_text_kind == "reasoning":
            return ContentReasoning(
                reasoning=field_text or None,
                summary=self.enveloped_text,
                reasoning_state=self.state,
            )
        return ContentReasoning(
            reasoning=self.enveloped_text,
            summary=field_text or None,
            reasoning_state=self.state,
        )


@dataclass(frozen=True)
class BundledReasoning:
    """One reasoning block of a Gemini response, as a bundle carries it.

    Attributes:
        at: Where the block goes among the response's other content: before the group numbered
            `at`, counting each tool call as a group and each run of text that only reasoning
            interrupts as one group. A block after all of them has the number of groups.
        block: The block. A bundle holds its texts, so nothing of it is left out.
    """

    at: int
    block: ContentReasoning


def is_json_only(state: DynamicData) -> bool:
    """Whether every value in `state` is a JSON value (no bytes, no entity ids): only such a state
    can cross a harness in an envelope."""
    try:
        json.dumps(thaw_fxtr_data(state.data), allow_nan=False)
    except (TypeError, ValueError):
        return False
    return True


def dropped_state_losses(output: Sequence[ChatMessage]) -> tuple[ResponseLoss, ...]:
    """What a harness is not sent of `output`'s reasoning: the state of each block whose state is
    not JSON values only (`is_json_only`), as one `reasoning_state_dropped` loss naming every such
    state type, or none. Every dialect's own state types are JSON values only, so such a state is
    always another's, and every harness dialect drops it (`_state_json`); the harness echoes the
    block without it, and the model reasons afresh on that turn."""
    counts: dict[str, int] = {}
    for message in output:
        if not isinstance(message, AssistantMessage):
            continue
        for block in message.content:
            if isinstance(block, ContentReasoning) and block.reasoning_state is not None:
                state = block.reasoning_state
                if not is_json_only(state):
                    counts[state.type] = counts.get(state.type, 0) + 1
    if not counts:
        return ()
    blocks = ", ".join(f"{n} with {state_type}" for state_type, n in sorted(counts.items()))
    return (
        ResponseLoss(
            "reasoning_state_dropped",
            f"reasoning block(s) sent without their state ({blocks}): a state that crosses a "
            "harness must be JSON values only",
        ),
    )


def _state_json(state: DynamicData | None) -> object:
    """`state` as the JSON an envelope carries: None for no state, and for a state that is not
    JSON values only (dropped, with a warning)."""
    if state is None:
        return None
    if not is_json_only(state):
        if state.type not in _warned_non_json:
            _warned_non_json.add(state.type)
            logger.warning(
                "dropping reasoning state of type %s on its way to a harness: a payload that "
                "crosses a harness must be JSON values only",
                state.type,
            )
        return None
    return thaw_fxtr_data(state.data)


def _state_from_json(value: object) -> DynamicData | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("reasoning_state is not an object")
    # `from_data` raises (a ValueError) for a mapping without a valid `$type` tag.
    return DynamicData.from_data(cast("JSONObject", value))


def _text_from_json(value: object, name: str) -> str | None:
    """A block's text as an envelope carries it: a string that is not empty, or None."""
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} is not a string with text")
    return value


def _json_bytes(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def envelope_text(
    field_text_kind: ReasoningTextKind,
    state: DynamicData | None,
    *,
    enveloped_text: str | None,
    redacted: bool,
) -> str:
    """The envelope for a string slot.

    Args:
        field_text_kind: Which of the block's texts the dialect's text field holds
            (`split_for_one_text_field`).
        state: The block's state, or None.
        enveloped_text: The block's other text, or None. The dialect's text field holds one
            text of the block. The envelope holds the other.
        redacted: Whether the block is redacted.
    """
    body = _json_bytes(
        {
            "field_text_kind": field_text_kind,
            "enveloped_text": enveloped_text,
            "redacted": redacted,
            "reasoning_state": _state_json(state),
        }
    )
    return ENVELOPE_PREFIX + base64.urlsafe_b64encode(body).decode("ascii").rstrip("=")


def envelope_bytes(blocks: Sequence[BundledReasoning]) -> str:
    """The bundle of a Gemini response's reasoning, for its `thoughtSignature`."""
    body = _json_bytes(
        {
            "blocks": [
                {
                    "at": bundled.at,
                    "reasoning": bundled.block.reasoning,
                    "summary": bundled.block.summary,
                    "redacted": bundled.block.redacted,
                    "reasoning_state": _state_json(bundled.block.reasoning_state),
                }
                for bundled in blocks
            ]
        }
    )
    framed = _ENVELOPE_PREFIX_BYTES + str(len(body)).encode("ascii") + b":" + body
    return base64.b64encode(framed).decode("ascii")


def _b64decode(value: str, *, urlsafe_only: bool = False) -> bytes | None:
    """`value` decoded as base64 in either alphabet (or only the URL-safe one), padding optional;
    None if it is not base64."""
    normalized = value if urlsafe_only else value.replace("+", "-").replace("/", "_")
    try:
        return base64.urlsafe_b64decode(normalized + "=" * (-len(normalized) % 4))
    except (binascii.Error, ValueError):
        return None


def _unwrap(body: bytes | None) -> EchoedReasoning:
    """The block an envelope body records. A body that does not decode loses its state (it was
    an envelope, so it is not the dialect's own state either)."""
    try:
        if body is None:
            raise ValueError("not base64")
        decoded = json.loads(body)
        if not isinstance(decoded, dict):
            raise ValueError("not an object")
        payload = cast("dict[str, object]", decoded)
        field_text_kind, redacted = payload.get("field_text_kind"), payload.get("redacted")
        if field_text_kind not in ("reasoning", "summary"):
            raise ValueError(f"unknown field_text_kind {field_text_kind!r}")
        if not isinstance(redacted, bool):
            raise ValueError("redacted is not a boolean")
        return EchoedReasoning(
            field_text_kind=cast("ReasoningTextKind", field_text_kind),
            state=_state_from_json(payload.get("reasoning_state")),
            enveloped_text=_text_from_json(payload.get("enveloped_text"), "enveloped_text"),
            redacted=redacted,
        )
    except (ValueError, UnicodeDecodeError) as error:
        logger.warning("dropping an unreadable reasoning envelope: %s", error)
        return EchoedReasoning(field_text_kind=None, state=None)


def read_text_slot(value: str, native: Callable[[str], TaggedDataclass]) -> EchoedReasoning:
    """What a string slot echoed back: an envelope, or else the dialect's own state, which
    `native` builds from the raw value. An envelope of another version cannot be read."""
    if value.startswith(ENVELOPE_PREFIX):
        return _unwrap(_b64decode(value[len(ENVELOPE_PREFIX) :], urlsafe_only=True))
    if value.startswith(_ANY_VERSION_PREFIX):
        logger.warning("dropping a reasoning envelope of another version")
        return EchoedReasoning(field_text_kind=None, state=None)
    return EchoedReasoning(field_text_kind=None, state=DynamicData.from_tagged(native(value)))


def read_bundles(value: str) -> tuple[BundledReasoning, ...] | None:
    """The reasoning blocks a Gemini `thoughtSignature` bundles, in order, across every bundle
    concatenated into it; None when it holds no bundle (a signature Gemini issued). Bytes before
    the first bundle are skipped: a Gemini signature streamed before a response's bundle was
    known, which the bundle carries too. Reading stops at the first bundle that does not decode,
    keeping the blocks before it. A bundle of another version holds no block that can be read."""
    raw = _b64decode(value)
    position = -1 if raw is None else raw.find(_ENVELOPE_PREFIX_BYTES)
    if raw is None or position < 0:
        if raw is not None and _ANY_VERSION_PREFIX_BYTES in raw:
            logger.warning("dropping a reasoning bundle of another version")
            return ()
        return None
    blocks: list[BundledReasoning] = []
    try:
        while position < len(raw):
            if not raw.startswith(_ENVELOPE_PREFIX_BYTES, position):
                raise ValueError("bytes after a bundle that are not another bundle")
            position += len(_ENVELOPE_PREFIX_BYTES)
            colon = raw.index(b":", position)
            length = int(raw[position:colon])
            body = raw[colon + 1 : colon + 1 + length]
            if len(body) != length:
                raise ValueError("a truncated bundle")
            position = colon + 1 + length
            blocks.extend(_bundled(json.loads(body)))
    except (ValueError, UnicodeDecodeError) as error:
        logger.warning("dropping the rest of an unreadable reasoning bundle: %s", error)
    return tuple(blocks)


def _bundled(payload: object) -> list[BundledReasoning]:
    if not isinstance(payload, dict):
        raise ValueError("not an object")
    entries = cast("dict[str, object]", payload).get("blocks")
    if not isinstance(entries, list):
        raise ValueError("no blocks")
    out: list[BundledReasoning] = []
    for entry in cast("list[object]", entries):
        if not isinstance(entry, dict):
            raise ValueError("a block that is not an object")
        fields = cast("dict[str, object]", entry)
        at, redacted = fields.get("at"), fields.get("redacted")
        if type(at) is not int or at < 0 or not isinstance(redacted, bool):
            raise ValueError("a block without a position or a redacted flag")
        out.append(
            BundledReasoning(
                at=at,
                block=ContentReasoning(
                    reasoning=_text_from_json(fields.get("reasoning"), "reasoning"),
                    summary=_text_from_json(fields.get("summary"), "summary"),
                    redacted=redacted,
                    reasoning_state=_state_from_json(fields.get("reasoning_state")),
                ),
            )
        )
    return out
