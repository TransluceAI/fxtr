"""Judging agent runs and transcripts: how they are written as prompt text, described and cited.

An agent run or a transcript is cited by line. A line citation says where in a long message a
claim rests.

Citing by line takes three parts that have to agree with each other:

- ``agent_run_to_prompt_text`` and ``transcript_to_prompt_text`` write the entity as the text
  the judge model reads. They put a label in front of each message block and each line. ``T0B1``
  is a block in an agent run, and ``B1`` is a block in a transcript given by itself. ``L0``,
  ``L1`` and so on are the lines within a block. ``message_lines`` says what counts as a line.
  ``R0``, ``R1`` and so on are the lines of the block's reasoning, counted apart from the ``L``
  lines. ``message_lines`` says what counts as a line of each kind.
- ``AGENT_RUN_LINES_FORMAT_INSTRUCTIONS_TEXT`` and ``TRANSCRIPT_LINES_FORMAT_INSTRUCTIONS_TEXT``
  explain that text to the model. For example, ``T0B3L4`` is a line, ``T0B3L4-6`` is a run of
  lines, and ``T0B3R0-2`` is a run of reasoning lines.
- ``agent_run_line_citation_validator`` checks the citations. Each one has to cite lines of an
  agent run or a transcript that exist. Its docstring lists what it sends back.

``AGENT_RUN_LINE_CITATION_FORMAT`` is the ``CustomFormat`` that holds the three. To use it,
write a citation field into the output schema with its ``schema`` method, and pass it to
``judge`` in ``custom_formats``.

A module for judging another kind of entity would have the same three parts, and a
``CustomFormat`` that holds them.
"""

import json
import re
from collections.abc import Mapping, Sequence
from typing import Literal

from behaviors.judging.citations import (
    ADDRESS_PATTERN,
    check_citation_addresses,
    is_padded_address,
    malformed_citation_problems,
    misnamed_citation_problems,
    quoted_text_ranges_in_citations,
    strings_in,
)
from behaviors.judging.judge import CustomFormat
from behaviors.types.agent_run import AgentRun, Transcript, TranscriptGroup
from behaviors.types.content import ContentReasoning, ContentText, ContentToolUse
from behaviors.types.json import JSONValue
from behaviors.types.message import ChatMessage
from fxtr.core.entities import Entity

_LINES_FORMAT_REST = """\
The line labels are not part of what was said. Each non-empty line of a message's text has one. A
tool call is written as <tool call>name({{...}})</tool call> with its JSON arguments, on one line
with one label. A block with role: tool holds a tool result.

A message can hold the agent's reasoning. The agent's own reasoning is written between <reasoning>
and </reasoning>. A summary of the reasoning, which the model provider wrote, is written between
<reasoning summary by the model provider> and </reasoning summary by the model provider>. A
message can have both. Each non-empty line of reasoning or of a summary has a label that starts
with R. R labels are numbered from R0 within their block, apart from the L labels:

<reasoning>
<|R0|>17*23 = 391
<|R1|>391 - 9 = 382
</reasoning>
<|L0|>The answer is 382.

<reasoning not sent by the model provider> means that the agent reasoned and the model provider
sent no text of the reasoning. <reasoning redacted by the model provider> means that the model
provider withheld the reasoning. Neither line is a choice of the agent or of this grading. Neither
line has a label, and neither can be cited.

When a tool call has an argument that is a string of several lines, or a string longer than 200
characters, the call's first line shows "<argument below>" in its place. The argument
follows the first line, between <|argument path|> and </|argument path|>, where path names the
argument. Each non-empty line of the argument has a label of its own, numbered after the call's
first line, and the call ends with </tool call> on a line of its own:

<|L2|><tool call>bash({{"command":"<argument below>"}})
<|argument command|>
<|L3|>cd /repo
<|L4|>pytest -x
</|argument command|>
</tool call>

A line's address is its block's label followed by its own: {block}L0 is line L0 of block {block}.
A run of lines is written with a hyphen: {block}L0-1 is lines L0 to L1 of block {block}. When a
claim rests on part of an argument shown below the call, cite those lines. A reasoning line is
cited the same way: {block}R0 is line R0 of block {block}, and {block}R0-1 is lines R0 to R1. A run
of lines is all L lines or all R lines.

Every citation has anchors after its address. The anchors name the part of the lines that the
claim rests on. This part is often less than a line, such as one statement of a long command.
Write the first characters of the part and its last characters, each in double quotes, with …
between them. {block}L0 "yt = te"…"ytr, yt" is the part of line L0 that starts with yt = te and
ends with ytr, yt. The part starts in the first cited line and ends in the last cited line, so
{block}L0-1 "yt = te"…"ytr, yt" is a part that starts in L0 and ends in L1. One anchor alone is
exactly that text: {block}L0 "te['labels']". Copy each anchor from the line exactly. An anchor is
at least 5 characters. An anchor must be in its line once only. When an anchor is in the line
more than once, make the anchor longer. An anchor can hold brackets, but not a double quote.

To cite whole lines, take the start anchor from the start of the first line. Take the end anchor
from the end of the last line. A tool call's first line starts with <tool call> and the tool's
name, so {block}L0 "<tool call>bash("…")</tool call>" is a whole call on line L0. The first line
of a call with an argument shown below often ends with a double quote, as in
<tool call>bash({{"command":"<argument below>"}}). Then the end anchor is "", so
{block}L0 "<tool call>bash("…"" is that whole first line. To cite a whole tool call with
arguments shown below, cite the run from its first line to its last. An anchor can
be shorter than 5 characters only when it is the whole line, such as "EOF". When no anchor can
start at the start of the first cited line, write "" as the start anchor. "" as the start anchor
is the start of that line. In the same way, when no anchor can end at the end of the last cited
line, write "" as the end anchor. No anchor can start or end there when every anchor at that
edge holds a double quote, or is in the line more than once.

To cite lines, write the name of the {entity}'s section, a colon, the address and its anchors in
square brackets: [<name>:{block}L0 "start"…"end"]. <name> is the name in the opening tag of the
section the {entity} is in. Never cite with the {entity}'s title. Write no space before or after
the colon. Every citation of the {entity} must name a line or a run of lines, and must have
anchors. A block's label alone ({block}) is not accepted, and neither is the section's name
alone. In a field that asks for citations, cite only lines like these. Any other citation there
is not accepted, including a citation of another entity. Cite the fewest lines that show the
point.
"""

AGENT_RUN_LINES_FORMAT_INSTRUCTIONS_TEXT = """\
## Agent run format

An agent run is one or more transcripts, each a sequence of labelled message blocks, and each
line of a message begins with a label of its own, numbered from L0 within its block:

<|transcript T0|>
<|T0 blocks|>
<|T0B0; role: user|>
<|L0|>...first line of the first message...
</|T0B0; role: user|>
<|T0B1; role: assistant|>
<|L0|>...first line of the second message...

<|L1|>...second line of the second message...
</|T0B1; role: assistant|>
</|T0 blocks|>
</|transcript T0|>

T0B1 is the second message of the first transcript.

The agent run, and each transcript, may start with a title (<|title|>...</|title|>) and a
description (<|description|>...</|description|>). A title is the agent run's or the transcript's
own name. It is not the name to cite by.
""" + _LINES_FORMAT_REST.format(block="T0B1", entity="agent run")
"""The text that explains to the model what ``agent_run_to_prompt_text`` writes, and how to cite an
agent run by line.
"""

TRANSCRIPT_LINES_FORMAT_INSTRUCTIONS_TEXT = """\
## Transcript format

A transcript is a sequence of labelled message blocks, and each line of a message begins with a
label of its own, numbered from L0 within its block:

<|blocks|>
<|B0; role: user|>
<|L0|>...first line of the first message...
</|B0; role: user|>
<|B1; role: assistant|>
<|L0|>...first line of the second message...

<|L1|>...second line of the second message...
</|B1; role: assistant|>
</|blocks|>

B1 is the second message.

The transcript may start with a title (<|title|>...</|title|>) and a description
(<|description|>...</|description|>). The title is the transcript's own name. It is not the name
to cite by.
""" + _LINES_FORMAT_REST.format(block="B1", entity="transcript")
"""The text that explains to the model what ``transcript_to_prompt_text`` writes, and how to cite a
transcript by line.
"""


def agent_run_transcripts(agent_run: AgentRun) -> tuple[Transcript, ...]:
    """The transcripts of ``agent_run``, in the order they are written and labelled.

    The top-level transcripts come first. Each group's transcripts follow. A group comes before
    the groups nested in it. The transcript at position n is labelled ``T<n>``.
    """
    transcripts = list(agent_run.transcripts)

    def visit(group: TranscriptGroup) -> None:
        transcripts.extend(group.transcripts)
        for child in group.groups:
            visit(child)

    for group in agent_run.groups:
        visit(group)
    return tuple(transcripts)


ARGUMENT_BELOW_MARKER = "<argument below>"
"""What the first line of a tool call shows in place of each argument shown below."""

LONG_ARGUMENT_LENGTH = 200
"""A string argument longer than this, in code points, is shown below the call even when it
has no newline. So a long one-line command is shown as plain text after the call's first line, and
a judge can copy anchors from it."""


def _is_shown_below(value: str) -> bool:
    """Whether a string argument is shown after the call's first line, on lines of its own."""
    return "\n" in value or len(value) > LONG_ARGUMENT_LENGTH


def _path_step(key: str, *, first: bool) -> str:
    """How the path to an argument writes one key.

    A key of letters, digits and ``_`` that does not start with a digit is written as it is,
    after a ``.`` unless it is the first step: ``edits``, ``.new_string``. Any other key is written
    as a JSON string in brackets, with each ``|`` escaped: ``["a.b"]``. So two arguments never
    have the same path, and a path never holds a newline or ``|>``, which would end its tag in
    the prompt text.

    The viewer's ``pathStep`` (``messages.tsx``) writes a key the same way.
    """
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return key if first else f".{key}"
    quoted = json.dumps(key, ensure_ascii=False).replace("|", "\\u007c")
    return f"[{quoted}]"


def _arguments_below(arguments: JSONValue) -> list[tuple[str, str]]:
    """The arguments of a tool call that are shown below the call, each with its path.

    An argument shown below is a string, at any depth in the arguments, that holds a newline
    (``"\\n"``) or is longer than ``LONG_ARGUMENT_LENGTH``. The arguments are searched depth
    first. The keys of an object are taken in sorted order, which is the order
    ``json.dumps(..., sort_keys=True)`` writes them in. The items of a list are taken in order.

    The viewer's ``argumentsBelow`` (``fxtr-view-behaviors``, ``messages.tsx``) finds the
    same arguments in the same order. The tests of both check the cases in that package's
    ``test/fixtures/message-lines.json``.

    Args:
        arguments: The arguments of a tool call (``ContentToolUse.input``).

    Returns:
        A ``(path, text)`` pair for each argument shown below. ``_path_step`` says how a path is
        written, such as ``command`` or ``edits[0].new_string``.
    """
    found: list[tuple[str, str]] = []

    def visit(value: JSONValue, path: str) -> None:
        if isinstance(value, str):
            if _is_shown_below(value):
                found.append((path, value))
        elif isinstance(value, dict):
            for key in sorted(value):
                visit(value[key], path + _path_step(key, first=not path))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                visit(item, f"{path}[{index}]")

    visit(arguments, "")
    return found


def _with_markers(value: JSONValue) -> JSONValue:
    """``value`` with each argument shown below replaced by ``ARGUMENT_BELOW_MARKER``."""
    if isinstance(value, str):
        return ARGUMENT_BELOW_MARKER if _is_shown_below(value) else value
    if isinstance(value, dict):
        return {key: _with_markers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_with_markers(item) for item in value]
    return value


LineKind = Literal["L", "R"]
"""The kind of a line a judge can cite: ``L`` for what a message says or does, and ``R`` for the
message's reasoning. A line's label starts with its kind."""

# A line of a message as the prompt writes it: the kind of its label, or None for a line with no
# label, and the line's text.
_PromptLine = tuple[LineKind | None, str]


def _text_prompt_lines(text: str, kind: LineKind = "L") -> list[_PromptLine]:
    """The lines of ``text``. A line that is not empty has a label of ``kind``."""
    return [(kind if line.strip() else None, line) for line in text.split("\n")]


def _tool_call_prompt_lines(content: ContentToolUse) -> list[_PromptLine]:
    """The lines a tool call is written as in the prompt.

    A call with no argument shown below is one line. Otherwise the call's first line shows its
    arguments with a marker in place of each argument shown below. Then each argument shown below
    follows between tags that name its path, and ``</tool call>`` closes the call.
    """
    arguments = json.dumps(
        _with_markers(content.input),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    below = _arguments_below(content.input)
    if not below:
        return [("L", f"<tool call>{content.name}({arguments})</tool call>")]
    lines: list[_PromptLine] = [("L", f"<tool call>{content.name}({arguments})")]
    for path, text in below:
        lines.append((None, f"<|argument {path}|>"))
        lines.extend(_text_prompt_lines(text))
        lines.append((None, f"</|argument {path}|>"))
    lines.append((None, "</tool call>"))
    return lines


REASONING_NOT_SENT = "<reasoning not sent by the model provider>"
"""The line written for a reasoning block that has no text and is not redacted. A provider
sends such a block when it returns only the state of the reasoning, such as encrypted
reasoning with no summary."""

REASONING_REDACTED = "<reasoning redacted by the model provider>"
"""The line written for a reasoning block that the provider redacted."""


def _reasoning_prompt_lines(content: ContentReasoning) -> list[_PromptLine]:
    """The lines a reasoning block is written as in the prompt.

    - The model's own reasoning is written between ``<reasoning>`` and ``</reasoning>``.
    - The provider's summary is written between ``<reasoning summary by the model provider>``
      and ``</reasoning summary by the model provider>``, after the reasoning if the block has
      both.
    - Each non-empty line of either text has an ``R`` label.
    - A block with no text has one line with no label: ``REASONING_REDACTED`` if the provider
      redacted the reasoning, and ``REASONING_NOT_SENT`` if not.
    """
    if content.redacted:
        return [(None, REASONING_REDACTED)]
    lines: list[_PromptLine] = []
    tagged = (
        ("reasoning", content.reasoning),
        ("reasoning summary by the model provider", content.summary),
    )
    for tag, text in tagged:
        if text is not None:
            lines.append((None, f"<{tag}>"))
            lines.extend(_text_prompt_lines(text, "R"))
            lines.append((None, f"</{tag}>"))
    return lines or [(None, REASONING_NOT_SENT)]


def _prompt_lines(message: ChatMessage) -> list[_PromptLine]:
    """The lines ``message`` is written as in the prompt.

    A line with a label is a line a judge can cite.

    ``message_lines`` and ``_message_to_prompt_text`` both read these, so a line's number is the
    same in both.
    """
    lines: list[_PromptLine] = []
    for content in message.content:
        if isinstance(content, ContentText):
            lines.extend(_text_prompt_lines(content.text))
        elif isinstance(content, ContentToolUse):
            lines.extend(_tool_call_prompt_lines(content))
        elif isinstance(content, ContentReasoning):
            lines.extend(_reasoning_prompt_lines(content))
    return lines


def message_lines(message: ChatMessage, kind: LineKind = "L") -> list[str]:
    """The lines of ``message`` that can be cited, with labels of ``kind``.

    Line ``n`` in the result is ``L<n>`` (or ``R<n>``) of the message's block, as
    ``agent_run_to_prompt_text`` and ``transcript_to_prompt_text`` label it.

    The ``L`` lines are read from the message's content in order:

    - Text: each non-empty line is a line. A line is empty when ``line.strip()`` is empty.
    - A tool call with no argument shown below: the call is one line,
      ``<tool call>name({...})</tool call>``.
    - A tool call with arguments shown below: the call's first line is a line,
      ``<tool call>name({...})``, with ``ARGUMENT_BELOW_MARKER`` in place of each
      argument shown below. Then each non-empty line of each argument shown below is a line.
    - Reasoning has no ``L`` lines.

    The ``R`` lines are read from the message's reasoning blocks in order. For each block, each
    non-empty line of the model's own reasoning is a line, then each non-empty line of the
    provider's summary. A block with no text has no lines.

    An argument shown below is a string, at any depth in a call's arguments, that holds a newline
    or is longer than ``LONG_ARGUMENT_LENGTH``. ``_arguments_below`` says the order they
    are taken in.

    The viewer counts lines the same way (``citableLines`` and ``citedLineCount`` in
    ``fxtr-view-behaviors``, ``messages.tsx``), so a citation opens at the lines it names.

    Args:
        message: The message.
        kind: ``L`` for the lines of what the message says or does, ``R`` for the lines of its
            reasoning.
    """
    return [text for line_kind, text in _prompt_lines(message) if line_kind == kind]


def _message_to_prompt_text(message: ChatMessage) -> str:
    lines: list[str] = []
    numbers: dict[LineKind, int] = {"L": 0, "R": 0}
    for kind, text in _prompt_lines(message):
        if kind is None:
            lines.append(text)
        else:
            lines.append(f"<|{kind}{numbers[kind]}|>{text}")
            numbers[kind] += 1
    return "\n".join(lines)


def _blocks_to_prompt_text(messages: Sequence[ChatMessage], label_prefix: str) -> str:
    return "\n".join(
        f"<|{label_prefix}B{index}; role: {message.role}|>\n"
        f"{_message_to_prompt_text(message)}\n"
        f"</|{label_prefix}B{index}; role: {message.role}|>"
        for index, message in enumerate(messages)
    )


def _describe(name: str | None, description: str | None) -> str:
    """The name and the description of an agent run or a transcript, each in tags of its own.

    The name is written as a title: ``<|title|>long-line-1</|title|>``. A bare name at the top of
    an entity's section reads as the name to cite the entity by, and a judge cites with it. The
    format instructions say that the title is not that name.
    """
    title = f"<|title|>{name}</|title|>\n" if name else ""
    about = f"<|description|>{description}</|description|>\n" if description else ""
    return title + about


def transcript_to_prompt_text(entity: Entity) -> str:
    """Write a ``Transcript`` as text for the judge model, with labels to cite it by.

    Each message block is labelled ``B0``, ``B1`` and so on. Each line of a block is labelled
    ``L0``, ``L1`` and so on within that block. ``message_lines`` says what counts as a line.
    Each line of a block's reasoning is labelled ``R0``, ``R1`` and so on
    (``message_lines`` with ``kind`` ``R``). Empty lines are kept, without a label.

    ``TRANSCRIPT_LINES_FORMAT_INSTRUCTIONS_TEXT`` explains this text to the model.
    ``agent_run_line_citation_validator`` checks the citations into it.
    """
    if not isinstance(entity, Transcript):
        raise TypeError(
            f"transcript_to_prompt_text takes a Transcript, not {type(entity).__name__}"
        )
    return (
        _describe(entity.name, entity.description)
        + f"<|blocks|>\n{_blocks_to_prompt_text(entity.messages, '')}\n</|blocks|>"
    )


def agent_run_to_prompt_text(entity: Entity) -> str:
    """Write an ``AgentRun`` as text for the judge model, with labels to cite it by.

    The transcripts are written in the order of ``agent_run_transcripts``. Each message block is
    labelled ``T<n>B<n>``: the transcript's number, then the block's. Each line of a block is
    labelled ``L0``, ``L1`` and so on within that block. ``message_lines`` says what counts as a
    line. Each line of a block's reasoning is labelled ``R0``, ``R1`` and so on
    (``message_lines`` with ``kind`` ``R``).

    ``AGENT_RUN_LINES_FORMAT_INSTRUCTIONS_TEXT`` explains this text to the model.
    ``agent_run_line_citation_validator`` checks the citations into it.
    """
    if not isinstance(entity, AgentRun):
        raise TypeError(f"agent_run_to_prompt_text takes an AgentRun, not {type(entity).__name__}")
    transcripts = "\n".join(
        f"<|transcript T{index}|>\n"
        f"{_describe(transcript.name, transcript.description)}"
        f"<|T{index} blocks|>\n"
        f"{_blocks_to_prompt_text(transcript.messages, f'T{index}')}\n"
        f"</|T{index} blocks|>\n"
        f"</|transcript T{index}|>"
        for index, transcript in enumerate(agent_run_transcripts(entity))
    )
    return _describe(entity.name, entity.description) + transcripts


# Labels are written with the digits 0-9 and no leading zeros, and an address must be a label
# exactly as written.
_NUMBER = r"(0|[1-9][0-9]*)"
_AGENT_RUN_ADDRESS = re.compile(rf"T{_NUMBER}B{_NUMBER}")
_TRANSCRIPT_ADDRESS = re.compile(rf"B{_NUMBER}")


def _number(digits: str) -> int | None:
    """``digits`` as a number, or None if Python refuses to read a number that long."""
    try:
        return int(digits)
    except ValueError:
        return None


def _block_address_problem(entity: Entity, address: str) -> str | None:
    """What is wrong with ``address`` as the label of a block of ``entity``, or None if nothing is.

    ``address`` is the part of a line address that comes before its lines, such as ``T0B1``.
    """
    if isinstance(entity, AgentRun):
        match = _AGENT_RUN_ADDRESS.fullmatch(address)
        if match is None:
            return _AGENT_RUN_LINES_REQUIRED
        transcripts = agent_run_transcripts(entity)
        transcript_index, block_index = _number(match.group(1)), _number(match.group(2))
        if transcript_index is None or transcript_index >= len(transcripts):
            return f"the agent run has {len(transcripts)} transcript(s), numbered from T0"
        block_count = len(transcripts[transcript_index].messages)
        if block_index is None or block_index >= block_count:
            return f"T{transcript_index} has {block_count} block(s), numbered from B0"
    elif isinstance(entity, Transcript):
        match = _TRANSCRIPT_ADDRESS.fullmatch(address)
        if match is None:
            return _TRANSCRIPT_LINES_REQUIRED
        block_index = _number(match.group(1))
        if block_index is None or block_index >= len(entity.messages):
            return f"the transcript has {len(entity.messages)} block(s), numbered from B0"
    return None


# Lines of one kind: ``L0``, ``L0-2``, ``L0-L2``, ``R0``, ``R0-2`` or ``R0-R2``.
_LINES = rf"(?:L{_NUMBER}(?:-L?{_NUMBER})?|R{_NUMBER}(?:-R?{_NUMBER})?)"
# The same, with named groups for the parts of a line address.
_NAMED_LINES = rf"(?P<kind>[LR])(?P<first>{_NUMBER})(?:-(?P=kind)?(?P<last>{_NUMBER}))?"
# A run from one kind of line to the other, such as ``B1R0-L2``, which no address may be. The
# groups are the block's label and the run.
_MIXED_RUN = re.compile(
    rf"((?:T{_NUMBER})?B{_NUMBER})(L{_NUMBER}-R{_NUMBER}|R{_NUMBER}-L{_NUMBER})"
)
_AGENT_RUN_LINE_ADDRESS = re.compile(
    rf"T(?P<transcript>{_NUMBER})B(?P<block>{_NUMBER}){_NAMED_LINES}"
)
_TRANSCRIPT_LINE_ADDRESS = re.compile(rf"B(?P<block>{_NUMBER}){_NAMED_LINES}")
# The shape of a block label or a line address, of an agent run or of a transcript.
_ANY_LABEL = rf"(?:T{_NUMBER})?B{_NUMBER}(?:{_LINES})?"
# What may follow a label: a space if there is one, then anchors in quotes (``_anchors_problem``).
# Inside quotes, it can hold brackets, as any address can (``ADDRESS_PATTERN``).
_ANCHOR_SUFFIX = rf'\s*(?="){ADDRESS_PATTERN}'
# The shape of an address of this format: a label, and anchors after it if there are any.
_ANY_ADDRESS = rf"{_ANY_LABEL}(?:{_ANCHOR_SUFFIX})?"
# A block or line label in brackets with no entity name, such as ``[T0B1L0-2]`` or
# ``[T0B1L0 "start"…"end"]``.
_LINE_LABEL_WITHOUT_NAME = re.compile(rf"\[{_ANY_ADDRESS}\]")
_AGENT_RUN_LINES_REQUIRED = (
    'an agent run is cited by a line and anchors, such as T0B1L0 "start"…"end", or by a run of'
    ' lines and anchors, such as T0B1L0-2 "start"…"end" or T0B1R0-2 "start"…"end"'
)
_TRANSCRIPT_LINES_REQUIRED = (
    'a transcript is cited by a line and anchors, such as B1L0 "start"…"end", or by a run of'
    ' lines and anchors, such as B1L0-2 "start"…"end" or B1R0-2 "start"…"end"'
)
_ONLY_LINES_CAN_BE_CITED = (
    "only an agent run or a transcript can be cited here, by line or by a run of lines"
)


# Anchors after a line address: ``"start"…"end"``, or ``"text"`` for a span that is that text.
_ANCHORS = re.compile(r'"([^"\n]*)"(?:\s*(?:…|\.\.\.)\s*"([^"\n]*)")?')
SHORTEST_ANCHOR_LENGTH = 5
"""The fewest code points an anchor can have. A shorter anchor too often matches more than once.

A shorter anchor is accepted when it is the whole line, with the spaces at its start and end
removed. So a citation can end on a short line, such as ``EOF`` or ``}``.
"""


def _matches(text: str, anchor: str) -> list[int]:
    """Where ``anchor`` starts in ``text``, at every match, including matches that overlap."""
    found: list[int] = []
    at = text.find(anchor)
    while at != -1:
        found.append(at)
        at = text.find(anchor, at + 1)
    return found


# A character of a word or a number. An anchor that ends partway through a word or a number cuts
# it: "epoch 1" cuts "epoch 10".
_WORD_CHARACTER = re.compile(r"[A-Za-z0-9_]")


def _only_match(text: str, anchor: str, found: list[int]) -> int | None:
    """The one match of ``anchor`` among ``found``, or None when there is not one.

    When there is more than one match, a match that cuts no word or number at either end wins,
    if it is the only such match. So in ``print('epoch 1'); print('epoch 10')``, the anchor
    ``print('epoch 1`` is the first statement. In the second statement, the anchor cuts ``10``.

    Args:
        text: The line the anchor is in.
        anchor: The anchor.
        found: Where the anchor starts in ``text``, at each match that counts.
    """
    if len(found) == 1:
        return found[0]

    def cuts(at: int) -> bool:
        end = at + len(anchor)
        cuts_start = (
            at > 0 and _WORD_CHARACTER.match(anchor[0]) and _WORD_CHARACTER.match(text[at - 1])
        )
        cuts_end = (
            end < len(text)
            and _WORD_CHARACTER.match(anchor[-1])
            and _WORD_CHARACTER.match(text[end])
        )
        return bool(cuts_start or cuts_end)

    whole = [at for at in found if not cuts(at)]
    return whole[0] if len(whole) == 1 else None


def _shortest_anchor_at_edge(line: str, side: Literal["start", "end"]) -> str | None:
    """The shortest anchor that ``_anchors_problem`` accepts at one edge of ``line``, or None.

    The edge is the first or the last character that is not a space. The anchor starts at the
    first such character (``side`` is ``start``), or ends at the last such character (``side`` is
    ``end``). The anchor has no ``"``. The anchor has at least ``SHORTEST_ANCHOR_LENGTH``
    characters, or is the whole line. ``_only_match`` picks the anchor's match at the edge.

    When ``_shortest_anchor_at_edge`` returns None, ``_anchors_problem`` accepts an empty anchor
    for that edge of the line.

    Args:
        line: The line.
        side: ``start`` or ``end``.
    """
    text = line.strip()
    edge = len(line) - len(line.lstrip()) if side == "start" else len(line.rstrip())
    for length in range(1, len(text) + 1):
        anchor = text[:length] if side == "start" else text[-length:]
        if '"' in anchor:
            return None
        if length < SHORTEST_ANCHOR_LENGTH and anchor != text:
            continue
        at = edge if side == "start" else edge - length
        if _only_match(line, anchor, _matches(line, anchor)) == at:
            return anchor
    return None


def _anchors_problem(
    lines: list[str],
    block_label: str,
    first: int,
    last: int,
    anchors: str,
    kind: LineKind = "L",
    other_lines: Sequence[str] = (),
) -> str | None:
    """What is wrong with the anchors after a line address, or None if nothing is.

    The anchors name a span of the cited lines. The span starts where the start anchor starts,
    in the first cited line. It ends where the end anchor ends, in the last cited line. ``"text"``
    alone is a span that is exactly ``text``: it is both anchors. Each anchor must match once
    only, so the span is never a guess:

    - The start anchor must be in the first cited line once.
    - The end anchor must be in the last cited line once. When the span is in one line, only
      the matches that end at or after the end of the start anchor count.
    - When an anchor matches more than once, ``_only_match`` can still pick one: the only match
      that cuts no word or number.
    - An anchor has at least ``SHORTEST_ANCHOR_LENGTH`` characters. A shorter anchor is accepted
      when it is its whole line, with the spaces at the line's start and end removed.
    - An empty start anchor (``""…"end"``) is the start of the first cited line. An empty end
      anchor (``"start"…""``) is the end of the last cited line. An empty anchor is accepted only
      when that edge of the line has no other anchor (``_shortest_anchor_at_edge``). So every line
      can be cited, even a line where each anchor would hold a ``"`` or match more than once.
      ``""`` alone is not accepted.

    The viewer finds the span by the same rules (``anchoredRange`` in ``fxtr-view-behaviors``,
    ``messages.tsx``).

    Args:
        lines: Every line of the cited kind in the cited message (``message_lines``).
        block_label: The label of the message's block, such as ``T0B4``.
        first: The number of the first cited line.
        last: The number of the last cited line.
        anchors: The text after the line address, such as ``"yt = te"…"ytr, yt"``.
        kind: The kind of the cited lines: ``L``, or ``R`` for reasoning lines.
        other_lines: Every line of the other kind in the cited message. When an anchor is in
            none of the cited kind's lines, these are searched, so the message can say that the
            anchor is in a line of the other kind.
    """
    match = _ANCHORS.fullmatch(anchors)
    if match is None:
        quotes = anchors.count('"')
        # An odd number of quotes is never read as a citation, so more than 4 is the case here.
        if quotes > 4:
            return _quote_in_anchor_problem(lines, block_label, first, last, quotes, kind)
        return (
            'the text after the lines is not anchors: write "start"…"end" with the first and last'
            ' characters of the span, or "text" for a span that is exactly that text'
        )
    start, end = match.group(1), match.group(2)
    if end is None and start == "":
        return (
            '"" alone names no text: write "start"…"end", and write "" as the start anchor or'
            " the end anchor only for an edge of a line that has no other anchor"
        )
    end = start if end is None else end
    first_label, last_label = f"{block_label}{kind}{first}", f"{block_label}{kind}{last}"
    edges: tuple[tuple[Literal["start", "end"], str, str, str], ...] = (
        ("start", start, lines[first], first_label),
        ("end", end, lines[last], last_label),
    )
    for side, anchor, line, label in edges:
        if anchor == "":
            edge = _shortest_anchor_at_edge(line, side)
            if edge is not None:
                return (
                    f'the {side} anchor is "", but {label} has an anchor at its {side}: write'
                    f' "{edge}". Write "" only when the {side} of the line has no other anchor'
                )
        elif len(anchor) < SHORTEST_ANCHOR_LENGTH and anchor != line.strip():
            return (
                f'the {side} anchor "{anchor}" has {len(anchor)} character(s): an anchor needs'
                f" at least {SHORTEST_ANCHOR_LENGTH}, and more when that many are in the line"
                " more than once. A shorter anchor is accepted only when it is the whole line"
            )
    if start == "":
        span_start = 0
    else:
        starts = _matches(lines[first], start)
        found_start = _only_match(lines[first], start, starts)
        if found_start is None:
            return _anchor_count_problem(
                "start", start, first_label, len(starts), lines, kind, block_label, other_lines
            )
        span_start = found_start
    if end == "":
        return None
    ends = _matches(lines[last], end)
    if first == last:
        ends = [at for at in ends if at + len(end) >= span_start + len(start)]
    if _only_match(lines[last], end, ends) is None:
        return _anchor_count_problem(
            "end",
            end,
            last_label,
            len(ends),
            lines,
            kind,
            block_label,
            other_lines,
            after_start=first == last,
        )
    return None


def _quote_in_anchor_problem(
    lines: list[str], block_label: str, first: int, last: int, quotes: int, kind: LineKind
) -> str:
    """The message for anchors that hold a double quote, so they cannot be read.

    Anchors have 2 or 4 double quotes. When the text after the line address has more, an anchor
    most likely holds a ``"`` copied from the line, such as from a tool call's JSON.
    The message gives the anchors for the whole cited lines, from ``_shortest_anchor_at_edge``.
    An edge with no anchor gets ``""``.

    Args:
        lines: Every line of the cited kind in the cited message.
        block_label: The label of the message's block, such as ``T0B4``.
        first: The number of the first cited line.
        last: The number of the last cited line.
        quotes: How many double quotes the text after the line address has.
        kind: The kind of the cited lines: ``L`` or ``R``.
    """
    start = _shortest_anchor_at_edge(lines[first], "start") or ""
    end = _shortest_anchor_at_edge(lines[last], "end") or ""
    cited = f"{block_label}{kind}{first}" if first == last else f"{block_label}{kind}{first}-{last}"
    return (
        f"the text after the lines has {quotes} double quotes, so it cannot be read as anchors."
        ' An anchor cannot hold a double quote: end it before the quote, or write "" for an edge'
        f' of a line that has no other anchor. For the whole of {cited}, write "{start}"…"{end}"'
    )


def _anchor_count_problem(
    side: str,
    anchor: str,
    line_label: str,
    count: int,
    lines: list[str],
    kind: LineKind,
    block_label: str,
    other_lines: Sequence[str],
    *,
    after_start: bool = False,
) -> str:
    """The message for an anchor that is not in its line once.

    Args:
        side: ``start`` or ``end``: which anchor of the pair this is.
        anchor: The anchor.
        line_label: The label of the line the anchor must be in, such as ``T0B4L3``.
        count: How many times the anchor is in that line.
        lines: Every line of the cited kind in the cited message. When the anchor is missing,
            these are searched, so the message can say which line has the anchor.
        kind: The kind of the cited lines: ``L`` or ``R``.
        block_label: The label of the cited message's block, such as ``T0B4``.
        other_lines: Every line of the other kind in the cited message. When the anchor is in
            none of ``lines``, these are searched too. A judge that cites a reasoning line with
            an ``L`` label, or the reverse, is told which line has the anchor.
        after_start: True when only the part of the line after the start anchor is searched.
            This is the case for an end anchor in the line of the start anchor.
    """
    where = f"{line_label} after the start anchor" if after_start else line_label
    if count > 1:
        return (
            f'the {side} anchor "{anchor}" is in {where} {count} times: make the anchor longer,'
            " or end it where a word or a number ends, so the anchor is in the line once"
        )
    elsewhere = [number for number, line in enumerate(lines) if anchor in line]
    if len(elsewhere) == 1:
        return (
            f'the {side} anchor "{anchor}" is not in {where}: the anchor is in {kind}{elsewhere[0]}'
        )
    other: LineKind = "R" if kind == "L" else "L"
    in_other = [number for number, line in enumerate(other_lines) if anchor in line]
    if not elsewhere and len(in_other) == 1:
        return (
            f'the {side} anchor "{anchor}" is not in {where}: the anchor is in'
            f" {block_label}{other}{in_other[0]}. L lines and R lines are numbered apart, so cite"
            f" the line as {block_label}{other}{in_other[0]}"
        )
    return f'the {side} anchor "{anchor}" is not in {where}: copy the anchor from the line exactly'


def _split_off_anchors(address: str) -> tuple[str, str | None]:
    """An address's line address, and the text after it, or None when there is none.

    The line address ends at the first space or ``"``: ``T0B4L3 "yt = te"`` is ``T0B4L3`` and
    ``"yt = te"``.
    """
    lines_address = re.match(r'[^\s"]*', address)
    assert lines_address is not None
    rest = address[lines_address.end() :].strip()
    return lines_address.group(0), rest or None


def _line_address_problem(entity: Entity, address: str) -> str | None:
    """What is wrong with ``address`` as lines of ``entity``, or None if nothing is.

    An address is a line address, such as ``T0B4L3-5`` or ``T0B4R0-2``, with anchors after it, such
    as ``T0B4L3 "yt = te"…"ytr, yt"``. An address with no anchors is sent back.
    ``_anchors_problem`` says what anchors are.

    A judge's answer and a coding agent's link (``fxtr jobs link``) must have anchors.
    ``line_citation_viewer_params`` also reads an address with no anchors, because a stored
    citation can have none.
    """
    lines_address, anchors = _split_off_anchors(address)
    if isinstance(entity, AgentRun):
        match = _AGENT_RUN_LINE_ADDRESS.fullmatch(lines_address)
        required = _AGENT_RUN_LINES_REQUIRED
    elif isinstance(entity, Transcript):
        match = _TRANSCRIPT_LINE_ADDRESS.fullmatch(lines_address)
        required = _TRANSCRIPT_LINES_REQUIRED
    else:
        # An entity of any other class has no lines, so nothing in it can be cited.
        return _ONLY_LINES_CAN_BE_CITED
    if match is None:
        mixed = _MIXED_RUN.fullmatch(lines_address)
        if mixed is not None:
            block = mixed.group(1)
            return (
                f"{lines_address} runs from one kind of line to the other: a run of lines is all L"
                f" lines or all R lines, such as {block}L0-2 or {block}R0-2"
            )
        return required
    block_label = lines_address[: match.start("kind")]
    block_problem = _block_address_problem(entity, block_label)
    if block_problem is not None:
        return block_problem
    messages = (
        agent_run_transcripts(entity)[int(match.group("transcript"))].messages
        if isinstance(entity, AgentRun)
        else entity.messages
    )
    kind: LineKind = "R" if match.group("kind") == "R" else "L"
    message = messages[int(match.group("block"))]
    lines = message_lines(message, kind)
    first = _number(match.group("first"))
    last = first if match.group("last") is None else _number(match.group("last"))
    if first is None or last is None or last >= len(lines):
        what = "reasoning line(s)" if kind == "R" else "line(s)"
        return f"{block_label} has {len(lines)} {what}, numbered from {kind}0"
    if first > last:
        return (
            "a run of lines is written from its first line to its last, such as"
            f" {block_label}{kind}0-2"
        )
    if anchors is None:
        return _no_anchors_problem(lines_address)
    other_lines = message_lines(message, "R" if kind == "L" else "L")
    return _anchors_problem(lines, block_label, first, last, anchors, kind, other_lines)


def _no_anchors_problem(lines_address: str) -> str:
    """The message for a citation that has lines but no anchors."""
    return (
        f'a citation needs anchors after its lines: {lines_address} "start"…"end", with the first'
        " and last characters of the part the claim rests on. For whole lines, take the start"
        " anchor from the start of the first line and the end anchor from the end of the last"
        " line"
    )


def agent_run_line_citation_validator(
    entities: Mapping[str, Entity], output_field_value: JSONValue
) -> str | None:
    """Check the citations in one field of a judge's answer. Each one has to cite lines of an
    agent run or a transcript.

    Accepted:

    - ``[run:T0B1L0 "start"…"end"]``: a part of one line of an agent run.
    - ``[run:T0B1L0-2 "start"…"end"]``: a part of a run of lines.
    - ``[run:T0B1L0 "text"]``: exactly that text in one line.
    - ``[run:T0B1R0-2 "start"…"end"]``: a part of a run of reasoning lines.
    - ``[transcript:B1L0 "start"…"end"]``: a part of a line of a transcript given by itself.

    ``_anchors_problem`` says what anchors are accepted.

    Sent back to the model:

    - A line, a block or a transcript that does not exist.
    - Lines with no anchors (``[run:T0B1L0]``).
    - Anchors that ``_anchors_problem`` does not accept.
    - A whole block (``[run:T0B1]``) or a whole entity (``[run]``).
    - Any citation of another kind of entity, such as a rubric: ``[rubric]`` or
      ``[rubric:paragraph 3]``. Only agent runs and transcripts have lines.
    - A label with no entity name (``[T0B1L0]``).
    - A citation that is not well formed: nothing after the colon (``[run:]``), a space before
      the colon (``[run :T0B1L0]``), or a space at the start or end of the address
      (``[run: T0B1L0]``).
    - A citation whose name is not an entity's: ``[agent_run:T0B1L0]``, or ``[Run]`` when the
      entity is named ``run``.

    Bracketed text that is not a citation is left alone, such as ``[sic]`` and
    ``[INFO: tests started]``.

    Args:
        entities: The entities given to ``judge``, under the names they were given.
        output_field_value: The value of a field of ``AGENT_RUN_LINE_CITATION_FORMAT``.

    Returns:
        None when every citation is accepted. Otherwise a message that lists each citation that
        is not, with the reason.
    """
    problems: list[str] = []
    required = {
        name: _AGENT_RUN_LINES_REQUIRED
        if isinstance(entity, AgentRun)
        else _TRANSCRIPT_LINES_REQUIRED
        if isinstance(entity, Transcript)
        else _ONLY_LINES_CAN_BE_CITED
        for name, entity in entities.items()
    }
    # A citation with no address cites the whole entity, which ``check_citation_addresses`` does
    # not look at, so it is found here.
    whole = re.compile(
        rf"\[({'|'.join(re.escape(name) for name in required)})\]" if required else r"(?!)"
    )
    for _, text in strings_in(output_field_value):
        problems.extend(misnamed_citation_problems(text, entities.keys(), _ANY_ADDRESS))
        problems.extend(malformed_citation_problems(text, entities.keys()))
        # A bracket inside an anchor is text copied from the entity, not a citation.
        quoted = quoted_text_ranges_in_citations(text)

        def starts_outside_anchors(match: re.Match[str]) -> bool:
            return not any(start <= match.start() < end for start, end in quoted)

        problems.extend(
            f"{match.group(0)} is not a citation: it has no entity name. Write the name, a colon"
            f" and the address, such as [<name>:{match.group(0)[1:-1]}]."
            for match in _LINE_LABEL_WITHOUT_NAME.finditer(text)
            if starts_outside_anchors(match)
        )
        problems.extend(
            f"{match.group(0)} is not a citation of lines: {required[match.group(1)]}."
            for match in whole.finditer(text)
            if starts_outside_anchors(match)
        )
    # An address with a space at its start or end was reported above as not well formed.
    address_problems = check_citation_addresses(
        entities,
        output_field_value,
        lambda entity, address: (
            None if is_padded_address(address) else _line_address_problem(entity, address)
        ),
    )
    if address_problems is not None:
        problems.append(address_problems)
    return "\n".join(problems) or None


_LINE_ADDRESS = re.compile(
    rf"^(?:T(\d+))?B(\d+)([LR])(\d+)(?:-\3?(\d+))?(?:\s*{_ANCHORS.pattern})?$"
)


def line_citation_viewer_params(address_in_entity: str) -> dict[str, JSONValue] | None:
    """The params that open a transcript's or an agent run's conversation view at the cited
    lines, which the view marks and scrolls to.

    The viewer's citation chips read an address the same way (``selectorOf`` in the
    ``fxtr-view-behaviors`` package's ``judging/judgment.tsx``).

    Args:
        address_in_entity: A line or lines of a block (``B3L4``, ``B3L4-6``), in transcript
            ``T1`` of an agent run when it starts with one (``T1B3L4``). The lines can be
            reasoning lines (``B3R0-2``). Anchors may follow the lines (``B3L4 "start"…"end"``).

    Returns:
        ``{"selector": {"message": 3, "lines": [4, 6]}}``, with ``"transcript": 1`` for an agent
        run's transcript. For reasoning lines, the selector also has ``"line_kind": "R"``, and
        ``lines`` count reasoning lines. With anchors, the selector also has
        ``"anchors": [start, end]``. For one anchor, ``start`` and ``end`` are the same. None for
        a block with no lines, or lines written last first.
    """
    match = _LINE_ADDRESS.match(address_in_entity)
    if match is None:
        return None
    first = int(match.group(4))
    last = first if match.group(5) is None else int(match.group(5))
    if last < first:
        return None
    selector: dict[str, JSONValue] = {"message": int(match.group(2)), "lines": [first, last]}
    if match.group(3) == "R":
        selector["line_kind"] = "R"
    if match.group(1) is not None:
        selector["transcript"] = int(match.group(1))
    if match.group(6) is not None:
        start = match.group(6)
        selector["anchors"] = [start, start if match.group(7) is None else match.group(7)]
    return {"selector": selector}


AGENT_RUN_LINE_CITATION_FORMAT = CustomFormat(
    name="citations",
    value_schema={"type": "string"},
    validator=agent_run_line_citation_validator,
    entity_to_prompt_text={
        AgentRun: agent_run_to_prompt_text,
        Transcript: transcript_to_prompt_text,
    },
    entity_instructions={
        AgentRun: AGENT_RUN_LINES_FORMAT_INSTRUCTIONS_TEXT,
        Transcript: TRANSCRIPT_LINES_FORMAT_INSTRUCTIONS_TEXT,
    },
    viewer_params=line_citation_viewer_params,
    address_problem=_line_address_problem,
)
"""The custom format for a text field that cites agent runs and transcripts by line, with anchors
that name the part of the lines a claim rests on, as in ``[run:T0B3L4 "start"…"end"]``.

It holds these things:

- The functions that write an agent run and a transcript as prompt text.
- The text that explains to the model what those functions write.
- The validator, which requires every citation to name lines that exist, with anchors in them.
- ``address_problem``, the same check for one address, which ``fxtr jobs link`` runs on a coding
  agent's citation.
- ``viewer_params``, which places an address in the viewer.

``AGENT_RUN_LINE_CITATION_FORMAT.schema(description=...)`` is the schema of such a field. The
description is also a place to explain the addresses the evidence can be cited by.
"""
