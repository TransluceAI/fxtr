"""Unit tests for stripping the injected scripts before they are copied into a container."""

import ast
import io
import tokenize
from collections.abc import Callable

import pytest

from behaviors.rollouts.agents.containers.stdio_tunnel import (
    read_listener_script_source,
    strip_python_source,
)
from behaviors.rollouts.agents.containers.stdio_tunnel.dialer import read_dialer_script_source


def test_stripped_source_is_valid_and_runs() -> None:
    stripped = strip_python_source(read_listener_script_source())
    # Executes on this interpreter with the constants intact (guard skips the serve() entrypoint).
    namespace: dict[str, object] = {"__name__": "_stripped_listener_test"}
    exec(compile(stripped, "<stripped-listener>", "exec"), namespace)
    assert (namespace["OPEN"], namespace["DATA"], namespace["CLOSE"], namespace["READY"]) == (
        1,
        2,
        3,
        4,
    )


def test_stripping_removes_docstrings_and_annotations() -> None:
    tree = ast.parse(strip_python_source(read_listener_script_source()))
    for node in ast.walk(tree):
        assert not isinstance(node, ast.AnnAssign), "annotations must be stripped for old Pythons"
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            has_docstring = (
                bool(body)
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            )
            assert not has_docstring
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.returns is None
            assert all(a.annotation is None for a in node.args.args)


def _explanatory_text(source: str) -> list[str]:
    """Every comment and docstring in `source`, as written."""
    fragments = [
        token.string
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type == tokenize.COMMENT
    ]
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            docstring = ast.get_docstring(node, clean=False)
            if docstring is not None:
                fragments.append(docstring)
    return [fragment.strip() for fragment in fragments if fragment.strip()]


@pytest.mark.parametrize(
    "read_source",
    [read_listener_script_source, read_dialer_script_source],
    ids=["listener", "dialer"],
)
def test_stripping_leaves_no_explanatory_text(read_source: Callable[[], str]) -> None:
    """No comment or docstring text reaches the container, whatever the prose happens to say.

    Derived from the source rather than a list of expected phrases, so rewording the scripts'
    documentation cannot break this, and text smuggled in as a runtime string is still caught.
    """
    source = read_source()
    fragments = _explanatory_text(source)
    assert fragments, "no comments or docstrings found, so this would pass without proving anything"
    stripped = strip_python_source(source)
    for fragment in fragments:
        assert fragment not in stripped


def test_stripping_shrinks_the_script() -> None:
    source = read_listener_script_source()
    assert len(strip_python_source(source)) < len(source)
