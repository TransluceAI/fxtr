"""fxtr finds a project's citation formats in its modules and in entry points, and chooses one
for each cited entity by the entity's type.

The formats here are plain objects with the attributes fxtr reads, and the entity classes are
plain classes with a type tag: fxtr itself never imports behaviors.
"""

from __future__ import annotations

import importlib.metadata
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fxtr.project import citation_formats
from fxtr.project.citation_formats import (
    DEFAULT_CITATION_FORMAT,
    CitationFormatError,
    citation_format_for_type,
    cited_class,
    find_citation_formats,
    is_citation_format,
)


class Transcript:
    @classmethod
    def fxtr_type_id(cls) -> str:
        return "test.Transcript.v1"


class Game:
    @classmethod
    def fxtr_type_id(cls) -> str:
        return "test.Game.v1"


def a_format(name: str, *cited: type) -> Any:
    """A citation format of ``name`` that cites ``cited``, with no check and no place."""
    return SimpleNamespace(
        name=name,
        entity_to_prompt_text={entity_class: str for entity_class in cited},
        entity_instructions={},
        address_problem=None,
        viewer_params=None,
    )


LINES = a_format(DEFAULT_CITATION_FORMAT, Transcript)
"""Stands in for behaviors' line format, which entry points give."""


class EntryPoint:
    """What ``importlib.metadata`` gives for one entry point."""

    def __init__(self, name: str, value: object) -> None:
        self.name = name
        self.value = f"test:{name}"
        self._loaded = value

    def load(self) -> object:
        return self._loaded


@pytest.fixture
def entry_points(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[EntryPoint]]:
    """The entry points fxtr sees, by group: only the line format, unless a test adds more."""
    groups: dict[str, list[EntryPoint]] = {
        citation_formats.CITATION_FORMATS_ENTRY_POINTS: [EntryPoint(LINES.name, LINES)],
        citation_formats.ENTITY_PROMPT_TEXT_ENTRY_POINTS: [],
    }
    monkeypatch.setattr(citation_formats, "_entry_points", lambda group: groups[group])
    return groups


@pytest.fixture
def project_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A directory on ``sys.path`` where a test writes the project's modules."""
    monkeypatch.syspath_prepend(str(tmp_path))
    names = set(sys.modules)
    yield tmp_path
    for name in set(sys.modules) - names:
        del sys.modules[name]


def write_module(directory: Path, name: str, text: str) -> str:
    (directory / f"{name}.py").write_text(text)
    return name


GAME_MODULE = """
from types import SimpleNamespace

class Game:
    @classmethod
    def fxtr_type_id(cls):
        return "test.Game.v1"

GAME_CITATIONS = SimpleNamespace(
    name="game_citations",
    entity_to_prompt_text={Game: str},
    entity_instructions={Game: "Events are numbered E0, E1, ..."},
    address_problem=lambda game, address: None,
    viewer_params=lambda address: {"event": int(address[1:])},
)
"""


# ---- finding ----


def test_a_format_in_a_project_module_is_found_with_no_entry_point(
    entry_points: Any, project_modules: Path
) -> None:
    module = write_module(project_modules, "cited", GAME_MODULE)
    found = find_citation_formats([module])
    assert sorted(found) == ["citations", "game_citations"]
    assert found["game_citations"] is sys.modules[module].GAME_CITATIONS


def test_a_format_a_module_imports_from_a_library_is_found_once(
    entry_points: Any, project_modules: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = SimpleNamespace(LINES=LINES)
    monkeypatch.setitem(sys.modules, "a_library", library)
    module = write_module(project_modules, "uses_lines", "from a_library import LINES\n")
    assert find_citation_formats([module]) == {"citations": LINES}


def test_two_formats_of_one_name_are_refused(entry_points: Any, project_modules: Path) -> None:
    module = write_module(
        project_modules,
        "own_lines",
        "from types import SimpleNamespace\n"
        "class Transcript:\n"
        "    @classmethod\n"
        "    def fxtr_type_id(cls):\n"
        "        return 'test.Transcript.v1'\n"
        "MINE = SimpleNamespace(name='citations', entity_to_prompt_text={Transcript: str},"
        " entity_instructions={}, address_problem=None, viewer_params=None)\n",
    )
    with pytest.raises(CitationFormatError, match="two citation formats are named 'citations'"):
        find_citation_formats([module])


def test_an_entry_point_must_have_its_formats_name(entry_points: Any) -> None:
    entry_points[citation_formats.CITATION_FORMATS_ENTRY_POINTS] = [
        EntryPoint("agent_run_lines", LINES)
    ]
    with pytest.raises(CitationFormatError, match="name the entry point 'citations'"):
        find_citation_formats([])
    entry_points[citation_formats.CITATION_FORMATS_ENTRY_POINTS] = [
        EntryPoint("citations", object())
    ]
    with pytest.raises(CitationFormatError, match="is not a citation format"):
        find_citation_formats([])


def test_a_module_that_does_not_import_is_named(entry_points: Any, project_modules: Path) -> None:
    module = write_module(project_modules, "broken", "raise RuntimeError('no')\n")
    with pytest.raises(CitationFormatError, match="broken, because it does not import: no"):
        find_citation_formats([module])


def test_only_formats_that_cite_entities_are_formats() -> None:
    class Exploding:
        def __getattr__(self, name: str) -> object:
            raise RuntimeError(name)

    assert is_citation_format(LINES)
    # A check of a value, such as a list with no repeats, cites no entity class.
    assert not is_citation_format(a_format("no_repeats"))
    # A class with the attributes is not an instance of a format.
    assert not is_citation_format(type("Lookalike", (), dict(vars(LINES))))
    assert not is_citation_format(Exploding())
    assert not is_citation_format(
        SimpleNamespace(name="partial", entity_to_prompt_text={Game: str})
    )


# ---- choosing ----


def test_the_default_wins_for_the_types_it_cites() -> None:
    stricter = a_format("strict_lines", Transcript)
    games = a_format("game_citations", Game)
    formats = {fmt.name: fmt for fmt in (LINES, stricter, games)}
    assert citation_format_for_type(formats, "test.Transcript.v1") is LINES
    assert citation_format_for_type(formats, "test.Transcript.v1", "strict_lines") is stricter
    assert citation_format_for_type(formats, "test.Game.v1") is games
    assert citation_format_for_type(formats, "test.Rubric.v1") is None
    assert cited_class(games, "test.Game.v1") is Game


def test_a_choice_that_is_not_one_format_is_refused() -> None:
    first, second = a_format("first_games", Game), a_format("second_games", Game)
    formats = {fmt.name: fmt for fmt in (LINES, first, second)}
    with pytest.raises(CitationFormatError, match="'first_games', 'second_games'"):
        citation_format_for_type(formats, "test.Game.v1")
    with pytest.raises(CitationFormatError, match="'citations' does not cite a test.Game.v1"):
        citation_format_for_type(formats, "test.Game.v1", "citations")
    with pytest.raises(CitationFormatError, match="no citation format 'lines'"):
        citation_format_for_type(formats, "test.Game.v1", "lines")


def test_the_installed_entry_points_name_formats_by_their_names() -> None:
    # Every installed format is found under its own name: a mismatch would refuse here.
    for entry in importlib.metadata.entry_points(group="fxtr.citation_formats"):
        assert entry.name == entry.load().name
