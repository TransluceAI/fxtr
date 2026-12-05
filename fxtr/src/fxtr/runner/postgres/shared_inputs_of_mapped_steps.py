"""The inputs that the calls of a mapped step share, kept in memory while the step runs.

A workflow that maps a step over many keys gives every call the inputs that are not mapped: a
rubric, say, or a model's settings. Each call has its own entity store, so each call would read
those inputs from the database. :class:`SharedInputsOfMappedSteps` is one table for a job runner, by
content ID, of the bytes of such inputs. An entity store looks in the table before it reads the
database (:meth:`~fxtr.runner.postgres.entities.PostgresEntityStorage.load_raw_bytes_many`).

- **The evaluator adds a mapped step, and removes it.** When the evaluator expands a mapped
  step, it adds the inputs that more than one call refers to
  (:meth:`SharedInputsOfMappedSteps.add_mapped_step`). When the step's run node settles, or the
  workflow attempt ends, the evaluator removes the step
  (:meth:`SharedInputsOfMappedSteps.remove_mapped_step`). The table then frees every entity that
  no other mapped step has.
- **What a shared input refers to is shared too.** A shared input is often an array that holds a
  reference to an entity, which each call then loads. The table has no bytes for such an entity
  at first. The first entity store that reads the entity from the database gives the table the
  bytes (:meth:`SharedInputsOfMappedSteps.add_if_referenced`). Only the entities that a shared input
  refers to directly are kept this way.
- **The table has no size limit and no eviction.** It has exactly the shared inputs of the
  mapped steps that run now.
- **An entry is never stale.** An entity's ID is the hash of the entity's bytes, and no code edits
  or deletes a row of the ``entities`` table.

The code that uses the table keeps two rules:

1. The table is only a shortcut. A load that does not find an ID in the table reads the database.
2. Only committed entities enter. A load from the table counts the ID as present in the
   database, so the table must not have an entity that a rollback removed.
"""

from __future__ import annotations

from collections.abc import Hashable, Mapping

from fxtr.core import codec
from fxtr.core.codec import iter_entity_ids


class SharedInputsOfMappedSteps:
    """The shared inputs of the mapped steps that one job runner runs now, by content ID. The
    module docstring says what enters the table and when it leaves.

    The tasks of one event loop may share a ``SharedInputsOfMappedSteps``. Two threads must not.
    """

    def __init__(self) -> None:
        # For each mapped step, the content IDs that the table keeps for it: the step's shared
        # inputs, and the entities that those inputs refer to directly.
        self._kept_for: dict[Hashable, frozenset[bytes]] = {}
        # How many mapped steps each content ID is kept for.
        self._mapped_steps_of: dict[bytes, int] = {}
        # The bytes and the type tag of each entity that the table has.
        self._entities: dict[bytes, tuple[bytes, str]] = {}

    def __len__(self) -> int:
        """How many entities the table has the bytes of."""
        return len(self._entities)

    def add_mapped_step(
        self, mapped_step: Hashable, shared_inputs: Mapping[bytes, tuple[bytes, str]]
    ) -> None:
        """Keep the shared inputs of a mapped step in memory, until
        :meth:`remove_mapped_step` is called for the step.

        The table also notes the entities that each shared input refers to directly. The table
        keeps their bytes once an entity store gives them (:meth:`add_if_referenced`).

        Args:
            mapped_step: What names the mapped step among the mapped steps of the job runner.
                The evaluator passes the workflow attempt's ID with the identity of the step's
                run node. A step that is in the table already is left as it is.
            shared_inputs: The stored bytes and the type tag of each input that more than one
                call of the step refers to, by content ID. Every input must be committed to the
                database.
        """
        if mapped_step in self._kept_for:
            return
        kept = set(shared_inputs)
        for encoded, _ in shared_inputs.values():
            kept.update(reference.cid for reference in iter_entity_ids(codec.decode(encoded)))
        self._kept_for[mapped_step] = frozenset(kept)
        for cid in kept:
            self._mapped_steps_of[cid] = self._mapped_steps_of.get(cid, 0) + 1
        for cid, entity in shared_inputs.items():
            self._entities.setdefault(cid, entity)

    def remove_mapped_step(self, mapped_step: Hashable) -> None:
        """Stop keeping entities for a mapped step. The table frees each entity that it kept
        only for this step.

        Args:
            mapped_step: The name that :meth:`add_mapped_step` was given. A step that is not in
                the table is ignored.
        """
        for cid in self._kept_for.pop(mapped_step, ()):
            mapped_steps = self._mapped_steps_of[cid] - 1
            if mapped_steps > 0:
                self._mapped_steps_of[cid] = mapped_steps
            else:
                del self._mapped_steps_of[cid]
                self._entities.pop(cid, None)

    def get(self, cid: bytes) -> tuple[bytes, str] | None:
        """The bytes and the type tag of an entity. ``None`` if the table does not have them.
        This method reads no database.

        Args:
            cid: The entity's content ID.
        """
        # PERF: without a hit here, every call of a mapped step reads each shared input from the
        # database, at 3 round trips for each read.
        # ``test_step_calls_do_not_read_an_input_that_they_share`` counts the reads.
        return self._entities.get(cid)

    def add_if_referenced(self, cid: bytes, encoded: bytes, type_tag: str) -> None:
        """Take the bytes of an entity that an entity store read from the database, if a shared
        input of a mapped step in the table refers to the entity. The table ignores any other
        entity, and an entity whose bytes it has already.

        Args:
            cid: The entity's content ID.
            encoded: The entity's stored bytes. The read's transaction must have committed.
            type_tag: The entity's type tag.
        """
        if cid in self._mapped_steps_of and cid not in self._entities:
            self._entities[cid] = (encoded, type_tag)
