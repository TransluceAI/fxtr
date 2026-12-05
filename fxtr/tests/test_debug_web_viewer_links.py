"""Viewer addresses written from Python spell what the frontend spells."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fxtr.runner.postgres.debug_web.viewer_links import (
    AddressError,
    Panel,
    format_address,
    format_field_path,
    format_fragment,
    parse_field_path,
)

CASES = json.loads(
    (Path(__file__).parents[2] / "frontend/test/fixtures/viewer-links.json").read_text()
)


def _panel(raw):
    return Panel(
        view=raw.get("view"),
        steps=tuple(raw.get("steps", ())),
        cid=raw.get("cid"),
        field_path=tuple(raw.get("fieldPath", ())),
        params=raw.get("params", {}),
        has_location=raw.get("hasLocation", True),
    )


@pytest.mark.parametrize("fixture", CASES, ids=lambda fixture: fixture["name"])
def test_spells_the_shared_address_cases(fixture):
    panels = [_panel(fixture["panel"])] if "panel" in fixture else []
    workflow = _panel(fixture["workflow"]) if "workflow" in fixture else None
    if panels:
        assert format_address(panels[0]) == fixture["address"]
    if workflow is not None:
        assert format_address(workflow) == fixture["workflowAddress"]
    assert format_fragment("J", panels, workflow=workflow) == fixture["fragment"]


@pytest.mark.parametrize(
    "workflow",
    [
        Panel(view="trace", cid="bafyreiabc"),
        Panel(view="trace", steps=("outer",), field_path=("output",)),
        Panel(view="experiment_readme", has_location=False),
    ],
)
def test_the_workflow_shown_is_a_step_path_alone(workflow):
    with pytest.raises(AddressError):
        format_fragment("J", [], workflow=workflow)


@pytest.mark.parametrize(
    "text, parts",
    [
        ("", []),
        (".output.transcript", ["output", "transcript"]),
        (".messages[2].content", ["messages", "2", "content"]),
        ('."a field"[0]', ["a field", "0"]),
    ],
)
def test_field_paths_round_trip(text, parts):
    assert parse_field_path(text) == parts
    assert format_field_path(parts) == text


@pytest.mark.parametrize("text", ["output", ".", "[x]", "[1", '."unclosed'])
def test_a_field_path_that_does_not_read_is_an_error(text):
    with pytest.raises(AddressError):
        parse_field_path(text)
