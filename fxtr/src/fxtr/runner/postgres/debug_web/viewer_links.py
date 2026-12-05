"""Viewer addresses and URLs, written from Python: what the job inspector links to.

This module writes the same text the frontend writes. Read these for the syntax:

- ``frontend/src/panes/address.ts``: addresses (a view, a location, params) and field paths.
- ``frontend/src/lib/urlState.ts``: the URL's fragment.

``frontend/test/fixtures/viewer-links.json`` holds cases that the Python tests and the frontend's
tests both check, so the two spellings stay the same.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_VIEW = re.compile(r"^[A-Za-z0-9_./-]+$")
_VALUE = re.compile(r"^[A-Za-z0-9_.-]+$")
_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")
_LITERALS = {"true", "false", "null"}
_INDEX = re.compile(r"^\d+$")
# What a URL's fragment would misread or mangle: urlState.ts's `encode`.
_UNSAFE = re.compile(r'[%&#+"<>`]|[^\x21-\x7e]')


class AddressError(ValueError):
    """A field path or address that does not read."""


def _json(value: Any) -> str:
    """``value`` as JavaScript's ``JSON.stringify`` writes it, object keys sorted."""
    return json.dumps(_canonical(value), separators=(",", ":"), ensure_ascii=False)


def _canonical(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _canonical(value[key]) for key in sorted(value)}
    if isinstance(value, Sequence) and not isinstance(value, str):
        return [_canonical(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)  # JavaScript writes 2.0 as 2
    return value


def _token(text: str, bare: re.Pattern[str] = _NAME) -> str:
    return text if bare.match(text) else _json(text)


def format_param_value(value: Any) -> str:
    """A param's value as an address writes it: bare when that reads back as the same string."""
    if isinstance(value, bool) or value is None:
        return _json(value)
    if isinstance(value, int | float):
        return _json(value)
    if isinstance(value, str):
        bare = _VALUE.match(value) and not _NUMBER.match(value) and value not in _LITERALS
        return value if bare else _json(value)
    return _json(value)


def parse_field_path(text: str) -> list[str]:
    """The parts of a field path: ``.name`` or ``."quoted name"`` for a field, ``[n]`` for a list
    item.

    Args:
        text: The field path, such as ``.messages[2].content``. An empty string is the value
            itself.

    Returns:
        Each field's name, and each list index as a string of digits.

    Raises:
        AddressError: If ``text`` is not a field path.
    """
    parts: list[str] = []
    at = 0
    while at < len(text):
        if text[at] == "[":
            end = text.find("]", at)
            index = text[at + 1 : end] if end > 0 else ""
            if not _INDEX.match(index):
                raise AddressError(f"{text!r}: a list index is digits in []")
            parts.append(index)
            at = end + 1
        elif text[at] == ".":
            at += 1
            if text.startswith('"', at):
                try:
                    name, end = json.JSONDecoder().raw_decode(text, at)
                except json.JSONDecodeError as exc:
                    raise AddressError(f"{text!r}: {exc}") from None
                parts.append(name)
                at = end
            else:
                match = re.compile(r"[A-Za-z0-9_-]+").match(text, at)
                if match is None:
                    raise AddressError(f"{text!r}: a field name is expected after '.'")
                parts.append(match.group())
                at = match.end()
        else:
            raise AddressError(f"{text!r}: a field path is made of .name and [n] parts")
    return parts


def format_field_path(parts: Sequence[str]) -> str:
    """A field path's text, from :func:`parse_field_path`'s parts."""
    return "".join(f"[{part}]" if _INDEX.match(part) else f".{_token(part)}" for part in parts)


@dataclass(frozen=True)
class Panel:
    """One panel a viewer link opens: a view of a location, with params.

    Attributes:
        view: The view's id: a renderer's or page's id, or a built-in (``table``,
            ``invocation``, ``tree``, ``code``, ``experiment_readme``). None for the default view.
        steps: The step path from the root workflow, one name per step. Empty with ``cid`` set, or
            for a view of no location.
        cid: The entity the panel shows, or None for a step.
        field_path: The parts of the field path below the step's invocation record or the entity.
        params: The dims' keys and the view's params, by name.
        has_location: False for a view of no location (``experiment_readme()``, a page).
    """

    view: str | None = None
    steps: tuple[str, ...] = ()
    cid: str | None = None
    field_path: tuple[str, ...] = ()
    params: Mapping[str, Any] = field(default_factory=dict)
    has_location: bool = True


def format_address(panel: Panel) -> str:
    """The panel's address, spelled as the viewer's URL spells it (no space after commas)."""
    args: list[str] = []
    if panel.has_location:
        if panel.cid is not None:
            location = f"cid:{_token(panel.cid)}"
        else:
            location = "/" + "/".join(_token(step) for step in panel.steps)
        args.append(location + format_field_path(panel.field_path))
    args.extend(
        f"{_token(name)}={format_param_value(panel.params[name])}" for name in sorted(panel.params)
    )
    view = "" if panel.view is None else _token(panel.view, _VIEW)
    return f"{view}({','.join(args)})"


def encode_fragment_value(text: str) -> str:
    """``text`` with what a URL's fragment would misread percent-encoded (urlState.ts's
    ``encode``)."""
    return _UNSAFE.sub(lambda match: quote(match.group(), safe=""), text)


def format_fragment(job: str, panels: Sequence[Panel], *, workflow: Panel | None = None) -> str:
    """The URL fragment, without its ``#``, that opens ``panels`` in job ``job``.

    Each panel is a browsing panel (``p=``), written with its absolute address.

    Args:
        job: The job's id.
        panels: The browsing panels, in order.
        workflow: The workflow invocation that the viewer shows in its center, the main area
            beside the panels (``w=``). This is not one of the panels: the viewer shows a
            ``trace`` or a ``flowchart`` only in the center. Set these fields of the ``Panel``:

            - ``view``: ``trace``, ``flowchart``, or a renderer of the workflow.
            - ``steps``: the workflow's step path from the root. Empty for the root workflow.
            - ``params``: the keys of the mapped workflows on the way.

            If ``workflow`` is None, the fragment has no ``w=``. The viewer then shows the
            workflow of the first panel's step.

    Raises:
        AddressError: If ``workflow`` names a cid, a field path, or no location.
    """
    parts = [("job", job)]
    if workflow is not None:
        if workflow.cid is not None or workflow.field_path or not workflow.has_location:
            raise AddressError(
                "the workflow in the center is a step path from the root, with no cid or field"
            )
        parts.append(("w", format_address(workflow)))
    parts.extend(("p", format_address(panel)) for panel in panels)
    return "&".join(f"{name}={encode_fragment_value(value)}" for name, value in parts)
