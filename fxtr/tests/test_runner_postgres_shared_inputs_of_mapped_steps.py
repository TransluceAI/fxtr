"""``SharedInputsOfMappedSteps``: what the table keeps for a mapped step, what it takes from an
entity store, and what it frees when a mapped step is removed."""

from __future__ import annotations

import pytest

pytest.importorskip("sqlalchemy")

from fxtr.core import codec  # noqa: E402
from fxtr.core.entity_data import EntityID, FxtrDataValue  # noqa: E402
from fxtr.runner.postgres.shared_inputs_of_mapped_steps import (
    SharedInputsOfMappedSteps,  # noqa: E402
)

TYPE_TAG = "fxtr.builtin.testing.node"


def entity(**fields: FxtrDataValue) -> tuple[bytes, tuple[bytes, str]]:
    """An entity as the table gets it: its content ID, and its bytes with its type tag."""
    encoded = codec.encode({"$type": TYPE_TAG, **fields})
    return codec.compute_cid(encoded), (encoded, TYPE_TAG)


def test_the_inputs_of_a_mapped_step_are_kept_until_the_step_is_removed() -> None:
    cid, stored = entity(name="rubric")
    table = SharedInputsOfMappedSteps()
    table.add_mapped_step("step", {cid: stored})
    assert table.get(cid) == stored
    table.remove_mapped_step("step")
    assert table.get(cid) is None and len(table) == 0


def test_an_input_of_two_mapped_steps_stays_until_both_are_removed() -> None:
    cid, stored = entity(name="rubric")
    table = SharedInputsOfMappedSteps()
    table.add_mapped_step("first", {cid: stored})
    table.add_mapped_step("second", {cid: stored})
    assert len(table) == 1  # one copy of the bytes
    table.remove_mapped_step("first")
    assert table.get(cid) == stored
    table.remove_mapped_step("second")
    assert table.get(cid) is None


def test_a_mapped_step_that_is_added_twice_is_removed_once() -> None:
    cid, stored = entity(name="rubric")
    table = SharedInputsOfMappedSteps()
    table.add_mapped_step("step", {cid: stored})
    table.add_mapped_step("step", {cid: stored})
    table.remove_mapped_step("step")
    assert len(table) == 0


def test_removing_a_mapped_step_that_is_not_in_the_table_changes_nothing() -> None:
    cid, stored = entity(name="rubric")
    table = SharedInputsOfMappedSteps()
    table.add_mapped_step("step", {cid: stored})
    table.remove_mapped_step("another step")
    assert table.get(cid) == stored


def test_the_table_takes_the_bytes_of_an_entity_that_a_shared_input_refers_to() -> None:
    child, stored_child = entity(name="the rubric's text")
    parent, stored_parent = entity(name="rubric", text=EntityID(cid=child))
    table = SharedInputsOfMappedSteps()
    table.add_mapped_step("step", {parent: stored_parent})
    assert table.get(child) is None  # the table has no bytes for the entity yet
    table.add_if_referenced(child, *stored_child)
    assert table.get(child) == stored_child
    table.remove_mapped_step("step")
    assert len(table) == 0


def test_the_table_ignores_an_entity_that_no_shared_input_refers_to() -> None:
    cid, stored = entity(name="rubric")
    other, stored_other = entity(name="a call's own input")
    table = SharedInputsOfMappedSteps()
    table.add_if_referenced(other, *stored_other)  # no mapped step is in the table
    table.add_mapped_step("step", {cid: stored})
    table.add_if_referenced(other, *stored_other)
    assert table.get(other) is None and len(table) == 1


def test_the_first_bytes_that_the_table_takes_for_an_entity_stay() -> None:
    child, stored_child = entity(name="the rubric's text")
    parent, stored_parent = entity(name="rubric", text=EntityID(cid=child))
    table = SharedInputsOfMappedSteps()
    table.add_mapped_step("step", {parent: stored_parent})
    table.add_if_referenced(child, *stored_child)
    table.add_if_referenced(child, b"other bytes", "other.type")
    assert table.get(child) == stored_child


def test_only_the_direct_references_of_a_shared_input_are_kept() -> None:
    grandchild, stored_grandchild = entity(name="deep")
    child, stored_child = entity(name="middle", below=EntityID(cid=grandchild))
    parent, stored_parent = entity(name="rubric", below=EntityID(cid=child))
    table = SharedInputsOfMappedSteps()
    table.add_mapped_step("step", {parent: stored_parent})
    table.add_if_referenced(child, *stored_child)
    table.add_if_referenced(grandchild, *stored_grandchild)
    assert table.get(child) == stored_child
    assert table.get(grandchild) is None


def test_an_entity_that_two_mapped_steps_refer_to_stays_until_both_are_removed() -> None:
    child, stored_child = entity(name="the rubric's text")
    first, stored_first = entity(name="first", text=EntityID(cid=child))
    second, stored_second = entity(name="second", text=EntityID(cid=child))
    table = SharedInputsOfMappedSteps()
    table.add_mapped_step("first", {first: stored_first})
    table.add_mapped_step("second", {second: stored_second})
    table.add_if_referenced(child, *stored_child)
    table.remove_mapped_step("first")
    assert table.get(child) == stored_child
    table.remove_mapped_step("second")
    assert len(table) == 0
