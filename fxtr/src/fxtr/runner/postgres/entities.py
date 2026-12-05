"""The entity store on Postgres: a write-behind :class:`~fxtr.core.entities.FxtrEntityStorage`.

The storage contract's ``store_raw_data`` and ``is_known`` are synchronous while the database is
not, so :class:`PostgresEntityStorage` keeps two pieces of local state:

* the **pending** entities, stored since the last :meth:`~PostgresEntityStorage.flush` and held
  in memory as encoded bytes until one is called; and
* the **confirmed** ids, those this instance has seen in the database: everything it has flushed
  or loaded, plus the direct references of every loaded value (which the storage invariant
  guarantees are in the database too).

An id is *known* when it is pending or confirmed. An entity that is in the database but that this
instance has never seen is therefore not known until it is loaded or checked with
:meth:`~PostgresEntityStorage.confirm_known`; this keeps ``is_known`` honest and synchronous.
Loads read pending entities from memory and everything else from the database.

**Shared inputs of mapped steps.** An instance may be made with a
:class:`~fxtr.runner.postgres.shared_inputs_of_mapped_steps.SharedInputsOfMappedSteps`, the
table of a job runner that keeps the inputs that the calls of a mapped step share.
:meth:`~PostgresEntityStorage.load_raw_bytes_many` is the one place that uses the table:

* A load looks in the pending entities, then in the table, then in the database.
* A load from the table confirms the id, as a load from the database does.
* A load from the database gives the table what the load read, when the read's transaction has
  committed. The table keeps an entity only if a shared input refers to the entity.

**Grouped reads.** A step attempt loads its entities one at a time, each in a transaction of its
own, and many step attempts do so at the same moment. An instance that was made with a
:class:`GroupedEntityReads` shares those transactions: a load that has to read the database, and
that has no transaction of the caller's, hands its ids to the ``GroupedEntityReads``. One task
reads the ids of the waiting loads, up to :data:`MAX_LOADS_PER_GROUP` of them, with one query in
one transaction. Two kinds of load are
never grouped:

* A load in a caller's transaction. That load must see what the transaction wrote.
* A load of more than :data:`MAX_IDS_PER_GROUPED_LOAD` ids. Such a load is one query for many ids
  already, and it would hold up the small loads behind it.

A flush is the durability point. It is usually part of a larger operation's transaction
(persisting an array that references the entities, say), so :meth:`~PostgresEntityStorage.flush`
takes the :class:`~fxtr.runner.postgres.database.Transaction` and does its bookkeeping only once
that transaction commits. Pending entities are lost if the process dies before a flush.
:func:`flush_entity_stores` flushes several instances with one insert, for the step attempts of a
job that finish at the same moment.

**One instance per writing context.** An instance is cheap: a buffer and a set over a shared
:class:`~fxtr.runner.postgres.database.Database`. Create one for each context that stores
entities and has a natural point at which it commits them: a client session in a notebook, or,
in the runner, one per attempt, flushed in every transaction the attempt opens and dropped when
the attempt's task ends. Each instance then has one committer, and also its own
view of what is known: an attempt's instance knows only what the attempt loaded or stored, which
is the visibility we want. Instances over the same database may freely store the same content;
the database deduplicates it (inserts are on-conflict-do-nothing, in sorted cid order so two
transactions inserting overlapping sets cannot deadlock).

Sharing one instance between tasks that commit independently is still correct, just not the
intended arrangement: a flush snapshots the pending map synchronously, inserts exactly the
snapshot, and on commit confirms and pops exactly the snapshot, so a store landing while a flush
is awaited stays pending for the next one, and two flushes of overlapping snapshots each land or
roll back on their own with idempotent bookkeeping. The cost is coupling through the database: a
transaction inserting an entity another uncommitted transaction has inserted waits for it.
"""

from __future__ import annotations

import dataclasses
import itertools
from collections import deque
from collections.abc import Iterable, Sequence

import anyio
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from fxtr.core import codec
from fxtr.core.codec import iter_entity_ids
from fxtr.core.entities import BoundID, Entity, FxtrEntityStorage
from fxtr.core.entity_data import (
    EntityID,
    EntityNotFoundError,
    FxtrDataValue,
    StorableFxtrDataValue,
    get_entity_type_tag,
)
from fxtr.runner.postgres.database import Database, Transaction, any_of
from fxtr.runner.postgres.schema import entities
from fxtr.runner.postgres.shared_inputs_of_mapped_steps import SharedInputsOfMappedSteps
from fxtr.storage.util import EncodedEntity, encode_for_store

_IDS_PER_QUERY = 10_000
"""The most stored ids one query of :meth:`PostgresEntityStorage.load_raw_data_many` reads."""

MAX_IDS_PER_GROUPED_LOAD = 100
"""A load of more ids than this is not grouped with other loads; see the module docstring."""

MAX_LOADS_PER_GROUP = 256
"""The most loads that one grouped read serves. A step attempt waits in one load at a time, so a
group is seldom larger than the number of step attempts that run at once. That number is 32 by
default (``RunLimits.steps``). The limit is well above the default, so it binds only for a job
that runs with a much larger step limit."""


async def _read_entities(tx: Transaction, cids: Iterable[bytes]) -> dict[bytes, tuple[bytes, str]]:
    """Read entities from the database.

    Args:
        tx: The transaction to read in.
        cids: The content IDs to read.

    Returns:
        The stored bytes and the type tag of each entity that the database has, by content ID.
    """
    rows = await tx.execute(
        select(entities.c.cid, entities.c.data, entities.c.type_tag).where(
            any_of(entities.c.cid, cids)
        )
    )
    return {bytes(row.cid): (bytes(row.data), row.type_tag) for row in rows}


@dataclasses.dataclass(eq=False)
class _WaitingLoad:
    """One load that waits for a grouped read.

    Attributes:
        cids: The content IDs that the load asks for.
        read: Set when the load has its answer, and when the grouped reads stop.
        found: The entities that the database has, by content ID. ``None`` until the read is
            done, and when the grouped reads stopped before they read this load.
        error: The exception that the read raised, or ``None``.
    """

    cids: Sequence[bytes]
    read: anyio.Event = dataclasses.field(default_factory=anyio.Event)
    found: dict[bytes, tuple[bytes, str]] | None = None
    error: Exception | None = None


class GroupedEntityReads:
    """Reads the entities that many tasks load at the same moment with one query.

    A task calls :meth:`read` with the content IDs of one load. One other task runs
    :meth:`run`. That task reads the IDs of the waiting loads in one transaction, up to
    :data:`MAX_LOADS_PER_GROUP` loads at a time, and gives each load its own entities.

    - **No timer.** A group is the loads that arrived while the group before was read. A load
      that arrives alone is read at once.
    - **A load is never refused.** While :meth:`run` is not running, :meth:`read` reads in a
      transaction of its own.

    The tasks of one event loop may share a ``GroupedEntityReads``. Two threads must not.

    Args:
        database: The database to read.
    """

    def __init__(self, database: Database) -> None:
        self._database = database
        self._waiting: deque[_WaitingLoad] = deque()
        self._arrived = anyio.Event()
        self._running = False

    async def read(self, cids: Sequence[bytes]) -> dict[bytes, tuple[bytes, str]]:
        """Read the entities of one load, in a group with the other loads that wait.

        If the calling task is cancelled, the load leaves at once.

        Args:
            cids: The content IDs to read.

        Returns:
            The stored bytes and the type tag of each entity that the database has, by content
            ID.

        Raises:
            Exception: The exception that the group's query raised. Every load of the group
                gets that exception.
        """
        if not self._running:
            return await self._read_alone(cids)
        load = _WaitingLoad(cids)
        self._waiting.append(load)
        self._arrived.set()
        try:
            await load.read.wait()
        except BaseException:
            if load in self._waiting:
                self._waiting.remove(load)
            raise
        if load.error is not None:
            raise load.error
        if load.found is None:
            # The grouped reads stopped before they read this load.
            return await self._read_alone(cids)
        return load.found

    async def run(self) -> None:
        """Read the waiting loads, one group at a time, until this task is cancelled.

        When this task is cancelled, each load that still waits, and that is not cancelled
        too, reads in a transaction of its own.
        """
        group: list[_WaitingLoad] = []
        self._running = True
        try:
            while True:
                if not self._waiting:
                    self._arrived = anyio.Event()
                    await self._arrived.wait()
                    continue
                count = min(MAX_LOADS_PER_GROUP, len(self._waiting))
                group = [self._waiting.popleft() for _ in range(count)]
                await self._read_group(group)
                group = []
        finally:
            self._running = False
            for load in (*group, *self._waiting):
                load.read.set()
            self._waiting.clear()

    async def _read_group(self, group: Sequence[_WaitingLoad]) -> None:
        """Read the content IDs of every load of a group with one query in one transaction, and
        give each load the entities that the load asked for."""
        # PERF: a step attempt makes at least 2 loads that no other attempt shares: its request
        # and its own slice of a mapped input. Without the group, each load is a transaction of
        # its own, 3 round trips. ``test_loads_at_the_same_moment_share_one_query`` counts the
        # queries.
        wanted = {cid for load in group for cid in load.cids}
        try:
            async with self._database.transaction() as tx:
                found = await _read_entities(tx, wanted)
        except Exception as error:
            for load in group:
                load.error = error
                load.read.set()
            return
        for load in group:
            load.found = {cid: found[cid] for cid in load.cids if cid in found}
            load.read.set()

    async def _read_alone(self, cids: Sequence[bytes]) -> dict[bytes, tuple[bytes, str]]:
        """Read the entities of one load in a transaction of its own."""
        async with self._database.transaction() as tx:
            return await _read_entities(tx, cids)


async def flush_entity_stores(tx: Transaction, stores: Sequence[PostgresEntityStorage]) -> None:
    """Write the pending entities of several entity stores with one insert.

    Each store keeps the rules of :meth:`PostgresEntityStorage.flush`. The insert writes a
    snapshot of the pending set of each store. When the transaction commits, each store
    counts its own snapshot as confirmed. If the transaction rolls back, every entity stays
    pending.

    Args:
        tx: The transaction to write in.
        stores: The entity stores to flush. Two of them may hold the same entity.
    """
    snapshots = [dict(store._pending) for store in stores]  # pyright: ignore[reportPrivateUsage]
    pending: dict[bytes, EncodedEntity] = {}
    for snapshot in snapshots:
        pending.update(snapshot)
    if not pending:
        return
    # PERF: one insert writes the result entities of every step attempt of a grouped completion.
    # With one flush for each store, each attempt has a transaction of its own for its
    # entities. ``test_step_attempts_that_finish_at_the_same_moment_complete_together`` counts the
    # transactions.
    # Sorted by cid so two transactions inserting overlapping sets cannot deadlock.
    rows = [
        {"cid": cid, "type_tag": pending[cid].type_tag, "data": pending[cid].encoded}
        for cid in sorted(pending)
    ]
    await tx.execute(insert(entities).on_conflict_do_nothing(), rows)

    def committed() -> None:
        for store, snapshot in zip(stores, snapshots, strict=True):
            store._confirmed.update(snapshot)  # pyright: ignore[reportPrivateUsage]
            for cid in snapshot:
                store._pending.pop(cid, None)  # pyright: ignore[reportPrivateUsage]

    tx.on_commit(committed)


class PostgresEntityStorage(FxtrEntityStorage):
    """Entity storage over the ``entities`` table of a :class:`Database`.

    Cheap to construct; make one per writing context (see the module docstring).

    Args:
        database: The database holding the ``entities`` table.
        grouped_reads: Where this instance hands the loads that can be read in a group (see the
            module docstring, "Grouped reads"). With ``None``, each load reads alone.
        shared_inputs_of_mapped_steps: The table that this instance reads before it reads the
            database (see the module docstring, "Shared inputs of mapped steps"). With ``None``,
            the instance reads no table.
    """

    def __init__(
        self,
        database: Database,
        *,
        grouped_reads: GroupedEntityReads | None = None,
        shared_inputs_of_mapped_steps: SharedInputsOfMappedSteps | None = None,
    ) -> None:
        self._database = database
        self._grouped_reads = grouped_reads
        self._shared_inputs_of_mapped_steps = shared_inputs_of_mapped_steps
        self._pending: dict[bytes, EncodedEntity] = {}
        self._confirmed: set[bytes] = set()

    @property
    def pending_count(self) -> int:
        """How many stored entities have not been flushed (and committed) yet."""
        return len(self._pending)

    def _is_known_cid(self, cid: bytes) -> bool:
        return cid in self._pending or cid in self._confirmed

    def is_known(self, entity_id: EntityID) -> bool:
        return self._is_known_cid(entity_id.cid)

    def store_raw_data_sync(self, data: StorableFxtrDataValue) -> EntityID:
        """Store a value synchronously; see :meth:`store_raw_data`. Nothing here needs to await:
        the store completes into the pending buffer (see the module docstring)."""
        cid, entity = encode_for_store(data, self._is_known_cid)
        self._pending[cid] = entity
        return EntityID(cid=cid)

    async def store_raw_data(self, data: StorableFxtrDataValue) -> EntityID:
        return self.store_raw_data_sync(data)

    def store_sync[T: Entity](self, entity: T) -> BoundID[T]:
        """Store an entity synchronously; see
        :meth:`~fxtr.core.entities.FxtrEntityStorage.store`."""
        entity_id = self.store_raw_data_sync(entity._fxtr_serialize())
        return BoundID(entity_id=entity_id, loader=entity._fxtr_loader())

    async def load_raw_data(
        self, entity_id: EntityID, tx: Transaction | None = None
    ) -> FxtrDataValue:
        """Load an entity and decode the entity's bytes. :meth:`load_raw_bytes` says where the
        bytes come from.

        Args:
            entity_id: The id.
            tx: The transaction to read in, so that entities flushed into it (by this or another
                store instance) are visible; ``None`` opens one just for this read.
        """
        loaded = await self.load_raw_bytes(entity_id, tx)
        if loaded is None:
            raise EntityNotFoundError(f"Entity not found in storage: {entity_id!r}")
        data = codec.decode(loaded[0])
        get_entity_type_tag(data)
        # The value and, by the storage invariant, everything it references are in the database
        # (or pending), so ids obtained by loading can be referenced from new values.
        self._confirmed.add(entity_id.cid)
        self._confirmed.update(ref.cid for ref in iter_entity_ids(data))
        return data

    async def load_raw_data_many(
        self, entity_ids: Sequence[EntityID], tx: Transaction | None = None
    ) -> list[FxtrDataValue]:
        """:meth:`load_raw_data` for many ids at once, in their order, reading the stored ones in
        one query per :data:`_IDS_PER_QUERY` ids (and opening no transaction when none has to be
        read).

        Args:
            entity_ids: The ids. Repeats are allowed.
            tx: The transaction to read in; ``None`` opens one just for this read.

        Raises:
            EntityNotFoundError: If any of them is not in storage.
        """
        found: list[tuple[bytes, str] | None] = []
        for batch in itertools.batched(entity_ids, _IDS_PER_QUERY):
            found.extend(await self.load_raw_bytes_many(batch, tx))
        values: list[FxtrDataValue] = []
        for entity_id, loaded in zip(entity_ids, found, strict=True):
            if loaded is None:
                raise EntityNotFoundError(f"Entity not found in storage: {entity_id!r}")
            data = codec.decode(loaded[0])
            get_entity_type_tag(data)
            self._confirmed.add(entity_id.cid)
            self._confirmed.update(ref.cid for ref in iter_entity_ids(data))
            values.append(data)
        return values

    async def load_raw_bytes(
        self, entity_id: EntityID, tx: Transaction | None = None
    ) -> tuple[bytes, str] | None:
        """The stored DRISL bytes and ``type_tag`` of an entity, verbatim, or ``None`` if it is not
        stored.

        For callers that want the encoded bytes as-is (a raw passthrough to a client that decodes
        them itself), rather than the decoded value :meth:`load_raw_data` returns. Serves the
        pending buffer and the shared inputs of mapped steps from memory and everything else
        from the database.
        This method does no decoding and no ``$type`` validation.

        Args:
            entity_id: The id.
            tx: The transaction to read in, so that entities flushed into it are visible; ``None``
                opens one just for this read.
        """
        (result,) = await self.load_raw_bytes_many([entity_id], tx)
        return result

    async def load_raw_bytes_many(
        self, entity_ids: Sequence[EntityID], tx: Transaction | None = None
    ) -> list[tuple[bytes, str] | None]:
        """:meth:`load_raw_bytes` for many ids at once, in their order.

        One query reads every id that is neither pending nor in the shared inputs of mapped
        steps. If no id needs the database, this method opens no transaction.

        Args:
            entity_ids: The ids. Repeats are allowed.
            tx: The transaction to read in. ``None`` reads in a transaction that this method
                opens, or in the transaction of a grouped read (see the module docstring).
        """
        shared = self._shared_inputs_of_mapped_steps
        results: list[tuple[bytes, str] | None] = [None] * len(entity_ids)
        stored: dict[bytes, list[int]] = {}
        for i, entity_id in enumerate(entity_ids):
            cid = entity_id.cid
            if (pending := self._pending.get(cid)) is not None:
                results[i] = pending.encoded, pending.type_tag
            elif shared is not None and (held := shared.get(cid)) is not None:
                # An entity in the shared inputs of mapped steps is in the database.
                self._confirmed.add(cid)
                results[i] = held
            else:
                stored.setdefault(cid, []).append(i)
        if not stored:
            return results

        def give_table_what_was_read() -> None:
            # Called only when the read's transaction has committed. The transaction may have
            # written a row that the read found, and the transaction may still roll back.
            if shared is not None:
                for cid, (data, type_tag) in found.items():
                    shared.add_if_referenced(cid, data, type_tag)

        if tx is not None:
            found = await _read_entities(tx, stored)
            if shared is not None:
                tx.on_commit(give_table_what_was_read)
        elif self._grouped_reads is not None and len(stored) <= MAX_IDS_PER_GROUPED_LOAD:
            found = await self._grouped_reads.read(tuple(stored))
            give_table_what_was_read()
        else:
            async with self._database.transaction() as own:
                found = await _read_entities(own, stored)
            give_table_what_was_read()
        for cid, loaded in found.items():
            self._confirmed.add(cid)
            for i in stored[cid]:
                results[i] = loaded
        return results

    async def flush(self, tx: Transaction | None = None) -> None:
        """Write every pending entity as part of a transaction.

        Writes a snapshot of the pending set taken when the call starts; entities stored after
        that stay pending for the next flush. Entities already present (stored by another
        process, say) are left untouched. Once the transaction commits, the snapshot's entities
        count as confirmed and leave the pending set; if it rolls back they stay pending.
        Flushing one instance from concurrent transactions is safe but not the intended
        arrangement (see the module docstring).

        Args:
            tx: The transaction to write in; ``None`` opens one just for this flush.
        """
        if tx is None:
            async with self._database.transaction() as own:
                await self.flush(own)
            return
        await flush_entity_stores(tx, [self])

    def assume_known(self, entity_ids: Iterable[EntityID]) -> None:
        """Mark ids as confirmed without consulting the database.

        For ids the caller has read from committed database state that the system guarantees
        references only existing entities: the rows of a project array, say, whose references
        were verified when they were written and whose entities are never deleted. This is what
        :meth:`load_raw_data` does for a loaded value's references; it is not for ids from
        anywhere else, which :meth:`confirm_known` checks.

        Args:
            entity_ids: The ids.
        """
        self._confirmed.update(entity_id.cid for entity_id in entity_ids)

    async def confirm_known(
        self, entity_ids: Iterable[EntityID], tx: Transaction | None = None
    ) -> frozenset[EntityID]:
        """Check which of the given ids are known, consulting the database for those this
        instance has not seen. Ids found there become known once the transaction commits.

        Args:
            entity_ids: The ids to check.
            tx: The transaction to query in, so that entities flushed into it earlier count;
                ``None`` opens one just for this check.

        Returns:
            The subset of ``entity_ids`` that are known after the check.
        """
        if tx is None:
            async with self._database.transaction() as own:
                return await self.confirm_known(entity_ids, own)
        ids = frozenset(entity_ids)
        unseen = [e.cid for e in ids if not self._is_known_cid(e.cid)]
        found: set[bytes] = set()
        for start in range(0, len(unseen), 10_000):
            result = await tx.execute(
                select(entities.c.cid).where(entities.c.cid.in_(unseen[start : start + 10_000]))
            )
            found.update(bytes(cid) for cid in result.scalars())
        if found:
            tx.on_commit(lambda: self._confirmed.update(found))
        return frozenset(e for e in ids if self._is_known_cid(e.cid) or e.cid in found)
