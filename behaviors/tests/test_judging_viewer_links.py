"""What fxtr's job inspector finds in behaviors: prompt text to read, where line citations open,
and whether a cited place exists.

A coding agent reads a transcript as the labelled text a judge reads, cites a label, and makes a
link that opens the viewer at those lines. These tests check that the parts agree:

- The ``fxtr.entity_prompt_text`` entry point gives the functions judges use.
- The ``fxtr.citation_formats`` entry point gives the line citation format, under the format's
  own name, ``citations``, which fxtr requires.
- The format's ``viewer_params`` reads a label as the viewer's citation chips do (``selectorOf``
  in the ``fxtr-view-behaviors`` package).
- The format's ``address_problem`` refuses a label or an anchor that is not in the transcript.
"""

import importlib.metadata

import pytest

from behaviors.judging.agent_run_evidence import (
    AGENT_RUN_LINE_CITATION_FORMAT,
    line_citation_viewer_params,
    transcript_to_prompt_text,
)
from behaviors.judging.defaults import DEFAULT_ENTITY_TO_PROMPT_TEXT
from behaviors.types.agent_run import Transcript
from behaviors.types.content import ContentText
from behaviors.types.message import AssistantMessage, UserMessage


def entry_point(group: str, name: str) -> object:
    [found] = [e for e in importlib.metadata.entry_points(group=group) if e.name == name]
    return found.load()


def test_the_entry_points_give_what_judges_use() -> None:
    assert entry_point("fxtr.entity_prompt_text", "behaviors") is DEFAULT_ENTITY_TO_PROMPT_TEXT
    fmt = entry_point("fxtr.citation_formats", AGENT_RUN_LINE_CITATION_FORMAT.name)
    assert fmt is AGENT_RUN_LINE_CITATION_FORMAT
    assert AGENT_RUN_LINE_CITATION_FORMAT.viewer_params is line_citation_viewer_params
    assert AGENT_RUN_LINE_CITATION_FORMAT.address_problem is not None


@pytest.mark.parametrize(
    "address, params",
    [
        ("B3L4", {"selector": {"message": 3, "lines": [4, 4]}}),
        ("B3L4-6", {"selector": {"message": 3, "lines": [4, 6]}}),
        ("B3L4-L6", {"selector": {"message": 3, "lines": [4, 6]}}),
        ("T1B3L4", {"selector": {"message": 3, "lines": [4, 4], "transcript": 1}}),
        ("B3", None),
        ("B3L6-4", None),
        ("chars 1-5", None),
        (
            'T1B3L4-6 "start"…"end. "',
            {
                "selector": {
                    "message": 3,
                    "lines": [4, 6],
                    "transcript": 1,
                    "anchors": ["start", "end. "],
                }
            },
        ),
        (
            "B3L4 \"te['x']\"",
            {"selector": {"message": 3, "lines": [4, 4], "anchors": ["te['x']"] * 2}},
        ),
        ('B3L4 "a"..."b"', {"selector": {"message": 3, "lines": [4, 4], "anchors": ["a", "b"]}}),
        ("B3L4 unquoted", None),
        ("B3R0-2", {"selector": {"message": 3, "lines": [0, 2], "line_kind": "R"}}),
        ("B3R0-R2", {"selector": {"message": 3, "lines": [0, 2], "line_kind": "R"}}),
        (
            'T1B3R1 "start"',
            {
                "selector": {
                    "message": 3,
                    "lines": [1, 1],
                    "line_kind": "R",
                    "transcript": 1,
                    "anchors": ["start", "start"],
                }
            },
        ),
        ("B3L0-R2", None),
        ("B3R0-L2", None),
    ],
)
def test_line_citations_open_as_select_of_reads_them(address: str, params: object) -> None:
    assert line_citation_viewer_params(address) == params


def test_a_label_in_the_prompt_text_opens_its_line() -> None:
    transcript = Transcript(
        name=None,
        description=None,
        messages=(
            UserMessage(content=(ContentText(text="Write a letter."),)),
            AssistantMessage(content=(ContentText(text="Dear Mom,\n\nI love you."),)),
        ),
    )
    text = transcript_to_prompt_text(transcript)
    assert "<|B1; role: assistant|>" in text and "<|L1|>I love you." in text
    assert line_citation_viewer_params("B1L1") == {"selector": {"message": 1, "lines": [1, 1]}}
    assert line_citation_viewer_params('B1L1 "I love"…"you."') == {
        "selector": {"message": 1, "lines": [1, 1], "anchors": ["I love", "you."]}
    }


def test_an_address_names_a_place_that_exists() -> None:
    transcript = Transcript(
        name=None,
        description=None,
        messages=(
            UserMessage(content=(ContentText(text="Write a letter."),)),
            AssistantMessage(content=(ContentText(text="Dear Mom,\n\nI love you."),)),
        ),
    )
    problem = AGENT_RUN_LINE_CITATION_FORMAT.address_problem
    assert problem is not None
    assert problem(transcript, 'B1L1 "I love"…"e you."') is None
    assert "2 block(s)" in (problem(transcript, 'B5L0 "Write"…"tter."') or "")
    assert "line(s)" in (problem(transcript, 'B1L9 "I love"…"e you."') or "")
    assert problem(transcript, 'B1L1 "I hate"…"e you."') is not None
    assert problem(transcript, "B1L1") is not None
