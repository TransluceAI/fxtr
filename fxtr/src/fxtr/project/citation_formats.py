"""The citation formats a project's citations are written in, and how fxtr finds them.

A citation names a place in an entity, such as a line of a transcript (``T0B3L4``) or an event
of a game (``E759``). A *citation format* says what such an address means for some entity
classes: how to write those entities as labelled text, how to check an address, and where in
the viewer an address opens. behaviors' ``CustomFormat`` is a citation format when it cites
entity classes. fxtr does not import behaviors, so :class:`CitationFormat` names the attributes
fxtr reads.

:func:`find_citation_formats` finds the formats in two places:

- The project's own modules (``[tool.fxtr] modules``), which fxtr imports anyway to register
  steps and workflows. A format defined at the top level of one of them is found with no other
  setup.
- The :data:`CITATION_FORMATS_ENTRY_POINTS` entry points, for libraries such as behaviors.

:func:`citation_format_for_type` chooses the format for a cited entity: the one a citation
names, else :data:`DEFAULT_CITATION_FORMAT` when it cites the entity's type, else the one
format that cites it. fxtr never makes up a format: a type that no format cites has no
addresses.

Standard library only, as the rest of :mod:`fxtr.project` that launchers import.
"""

from __future__ import annotations

import importlib
import importlib.metadata
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Protocol

from fxtr.project.config import ProjectError

CITATION_FORMATS_ENTRY_POINTS = "fxtr.citation_formats"
"""The entry-point group of a library's citation formats. Each entry point loads one
:class:`CitationFormat`, and its name must be the format's ``name``."""

ENTITY_PROMPT_TEXT_ENTRY_POINTS = "fxtr.entity_prompt_text"
"""The entry-point group of functions that write an entity as labelled text, for entity classes
that no citation format cites. Each entry point loads a mapping from an entity class to a
function that takes an instance and returns its text."""

DEFAULT_CITATION_FORMAT = "citations"
"""The format a citation gets when it names none and this format cites its entity's type:
behaviors' line citations (``T0B3L4``), as its judges write them."""


class CitationFormat(Protocol):
    """The attributes fxtr reads from a citation format, so that fxtr need not import behaviors.

    behaviors' ``CustomFormat`` has these attributes. Nothing subclasses this class.

    Attributes:
        name: The format's name. A judge's schema names it (``"format": "game_citations"``), and a
            citation names it in ``citation_format``.
        entity_to_prompt_text: The entity classes the format cites, each with the function that
            writes an instance as the labelled text that addresses name. In behaviors this
            mapping says how a judge writes the entities. For a citation format, those are the
            classes it cites.
        entity_instructions: For each class, the text that explains its labels and how to cite
            them.
        address_problem: A function that takes one cited entity and one address, and returns
            what is wrong with the address in that entity, or None. None when the format has no
            such check: its addresses are then not checked.
        viewer_params: A function that takes an address and returns the view params that open
            the entity there, or None for an address it cannot place. None when no address can
            be placed.
    """

    name: str
    entity_to_prompt_text: Mapping[type, Callable[[Any], str]]
    entity_instructions: Mapping[type, str]
    address_problem: Callable[[Any, str], str | None] | None
    viewer_params: Callable[[str], dict[str, Any] | None] | None


class CitationFormatError(ProjectError):
    """The project's citation formats cannot be found or chosen. The message says why."""


def is_citation_format(value: object) -> bool:
    """Whether ``value`` is a citation format: it has a string ``name``, an
    ``entity_to_prompt_text`` mapping with at least one entity class, and the attributes
    ``address_problem`` and ``viewer_params``. A behaviors ``CustomFormat`` that cites no entity
    class, such as a check for a list with no repeats, is not one."""
    if isinstance(value, type):
        return False
    try:
        name = getattr(value, "name", None)
        cited = getattr(value, "entity_to_prompt_text", None)
    except Exception:  # noqa: BLE001 - any object can sit in a module, with any __getattr__
        return False
    return (
        isinstance(name, str)
        and isinstance(cited, Mapping)
        and any(_type_tag(entity_class) is not None for entity_class in cited)
        and hasattr(value, "address_problem")
        and hasattr(value, "viewer_params")
    )


def find_citation_formats(modules: Iterable[str]) -> dict[str, CitationFormat]:
    """Find the citation formats in the project's modules and in the entry points, by name.

    The same format found twice, such as a project module that imports behaviors' format, is
    found once.

    Args:
        modules: The project's modules (``[tool.fxtr] modules``). This function imports them; a
            project's client has imported them already.

    Returns:
        Each format, under its ``name``.

    Raises:
        CitationFormatError: If a module does not import, two different formats have one name,
            or an entry point's name is not its format's ``name``.
    """
    found: dict[str, tuple[CitationFormat, str]] = {}

    def add(fmt: CitationFormat, where: str) -> None:
        held = found.get(fmt.name)
        if held is None:
            found[fmt.name] = (fmt, where)
        elif held[0] is not fmt:
            raise CitationFormatError(
                f"two citation formats are named {fmt.name!r}: {held[1]} and {where}. Rename one"
                " of them: a citation names its format by its name"
            )

    for module_name in modules:
        try:
            module = importlib.import_module(module_name)
        except Exception as exc:
            raise CitationFormatError(
                f"cannot read the citation formats of {module_name}, because it does not import:"
                f" {exc}"
            ) from exc
        for attribute, value in vars(module).items():
            if is_citation_format(value):
                add(value, f"{module_name}.{attribute}")
    for entry in _entry_points(CITATION_FORMATS_ENTRY_POINTS):
        fmt = entry.load()
        where = f"the entry point {entry.name!r} ({entry.value})"
        if not is_citation_format(fmt):
            raise CitationFormatError(f"{where} is not a citation format")
        if entry.name != fmt.name:
            raise CitationFormatError(
                f"{where} loads the citation format {fmt.name!r}: name the entry point"
                f" {fmt.name!r}, as citations name the format"
            )
        add(fmt, where)
    return {name: fmt for name, (fmt, _) in found.items()}


def cited_class(fmt: CitationFormat, type_tag: str) -> type | None:
    """The entity class with this type tag that ``fmt`` cites, or None when it cites no such
    class."""
    for entity_class in fmt.entity_to_prompt_text:
        if _type_tag(entity_class) == type_tag:
            return entity_class
    return None


def citation_format_for_type(
    formats: Mapping[str, CitationFormat], type_tag: str, name: str | None = None
) -> CitationFormat | None:
    """The citation format for an entity of a type.

    Args:
        formats: The formats to choose from (:func:`find_citation_formats`).
        type_tag: The cited entity's type tag, such as ``"local.clocktower_fxtr.Game.v1"``.
        name: The format a citation names, or None when it names none.

    Returns:
        The format named ``name``. Without a name, :data:`DEFAULT_CITATION_FORMAT` when it cites
        the type, else the one format that cites the type, else None.

    Raises:
        CitationFormatError: If no format is named ``name``, the named format does not cite the
            type, or several formats other than the default cite the type.
    """
    if name is not None:
        fmt = formats.get(name)
        if fmt is None:
            known = ", ".join(sorted(formats)) or "none"
            raise CitationFormatError(f"no citation format {name!r} (the formats: {known})")
        if cited_class(fmt, type_tag) is None:
            raise CitationFormatError(
                f"the citation format {name!r} does not cite a {type_tag}: it cites"
                f" {_cited_types(fmt)}"
            )
        return fmt
    default = formats.get(DEFAULT_CITATION_FORMAT)
    if default is not None and cited_class(default, type_tag) is not None:
        return default
    citing = sorted(
        (fmt for fmt in formats.values() if cited_class(fmt, type_tag) is not None),
        key=lambda fmt: fmt.name,
    )
    if len(citing) > 1:
        names = ", ".join(repr(fmt.name) for fmt in citing)
        raise CitationFormatError(
            f"several citation formats cite a {type_tag}: {names}. Name one in the panel's"
            " citation_format"
        )
    return citing[0] if citing else None


def entity_prompt_text_writers() -> dict[str, tuple[type, Callable[[Any], str]]]:
    """The functions of the :data:`ENTITY_PROMPT_TEXT_ENTRY_POINTS` entry points, by the type
    tag of the class each writes."""
    writers: dict[str, tuple[type, Callable[[Any], str]]] = {}
    for entry in _entry_points(ENTITY_PROMPT_TEXT_ENTRY_POINTS):
        for entity_class, write in entry.load().items():
            type_tag = _type_tag(entity_class)
            if type_tag is not None:
                writers[type_tag] = (entity_class, write)
    return writers


def _entry_points(group: str) -> Iterable[importlib.metadata.EntryPoint]:
    return importlib.metadata.entry_points(group=group)


def _type_tag(entity_class: object) -> str | None:
    type_id = getattr(entity_class, "fxtr_type_id", None)
    tag = type_id() if callable(type_id) else None
    return tag if isinstance(tag, str) else None


def _cited_types(fmt: CitationFormat) -> str:
    tags = sorted(filter(None, map(_type_tag, fmt.entity_to_prompt_text)))
    return ", ".join(tags) or "nothing"


__all__ = [
    "CITATION_FORMATS_ENTRY_POINTS",
    "DEFAULT_CITATION_FORMAT",
    "ENTITY_PROMPT_TEXT_ENTRY_POINTS",
    "CitationFormat",
    "CitationFormatError",
    "cited_class",
    "citation_format_for_type",
    "entity_prompt_text_writers",
    "find_citation_formats",
    "is_citation_format",
]
