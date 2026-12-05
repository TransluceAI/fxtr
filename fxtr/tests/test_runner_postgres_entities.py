"""The Postgres entity store: buffering, flushing, what is known, and persistence."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

import anyio
import pytest
from postgres_testing import entity_queries, queried_cids

from fxtr.core import codec
from fxtr.core.entity_data import (
    EntityID,
    EntityNotFoundError,
    FxtrDataValue,
    InvalidEntityDataError,
    UnknownReferenceError,
)
from fxtr.entity_defns.array import Array
from fxtr.entity_defns.schema import IdSchema, optional, struct_of

pytest.importorskip("sqlalchemy")

from sqlalchemy import select  # noqa: E402

from fxtr.runner.postgres import entities as entities_module  # noqa: E402
from fxtr.runner.postgres.database import Database  # noqa: E402
from fxtr.runner.postgres.entities import (  # noqa: E402
    MAX_IDS_PER_GROUPED_LOAD,
    GroupedEntityReads,
    PostgresEntityStorage,
    flush_entity_stores,
)
from fxtr.runner.postgres.schema import entities  # noqa: E402
from fxtr.runner.postgres.shared_inputs_of_mapped_steps import (
    SharedInputsOfMappedSteps,  # noqa: E402
)

pytestmark = pytest.mark.anyio

NODE_TYPE = "test.fxtr.node"


def node(**fields: FxtrDataValue) -> dict[str, FxtrDataValue]:
    return {"$type": "fxtr.builtin.testing.node", **fields}


def id_of(value: FxtrDataValue) -> EntityID:
    return EntityID(cid=codec.compute_cid(codec.encode(value)))


async def test_store_load_before_flush(database: Database) -> None:
    store = PostgresEntityStorage(database)
    value = node(a=1, b=[2, 3], c=b"\x04")
    entity_id = await store.store_raw_data(value)
    assert store.is_known(entity_id)
    assert store.pending_count == 1
    assert await store.load_raw_data(entity_id) == value
    # Nothing has reached the database yet.
    other = PostgresEntityStorage(database)
    assert not other.is_known(entity_id)
    with pytest.raises(EntityNotFoundError):
        await other.load_raw_data(entity_id)


async def test_flush_persists_for_other_instances(database: Database) -> None:
    store = PostgresEntityStorage(database)
    value = node(x="persisted")
    entity_id = await store.store_raw_data(value)
    await store.flush()
    assert store.pending_count == 0
    assert store.is_known(entity_id)
    other = PostgresEntityStorage(database)
    assert await other.load_raw_data(entity_id) == value
    assert other.is_known(entity_id)
    await store.flush()  # nothing pending: a no-op


async def test_flush_is_idempotent_across_instances(database: Database) -> None:
    """Two instances storing the same content both flush without conflict."""
    value = node(same=True)
    first, second = PostgresEntityStorage(database), PostgresEntityStorage(database)
    assert await first.store_raw_data(value) == await second.store_raw_data(value)
    await first.flush()
    await second.flush()
    async with database.transaction() as conn:
        count = len((await conn.execute(select(entities.c.cid))).all())
    assert count == 1


async def test_unseen_entities_are_unknown_until_confirmed(database: Database) -> None:
    writer = PostgresEntityStorage(database)
    entity_id = await writer.store_raw_data(node(n=1))
    await writer.flush()
    reader = PostgresEntityStorage(database)
    assert not reader.is_known(entity_id)
    with pytest.raises(UnknownReferenceError):
        await reader.store_raw_data(node(ref=entity_id))
    absent = id_of(node(n="absent"))
    assert await reader.confirm_known([entity_id, absent]) == {entity_id}
    assert reader.is_known(entity_id)
    assert not reader.is_known(absent)
    await reader.store_raw_data(node(ref=entity_id))


async def test_loading_confirms_direct_references(database: Database) -> None:
    writer = PostgresEntityStorage(database)
    leaf_id = await writer.store_raw_data(node(leaf=True))
    parent_id = await writer.store_raw_data(node(child=leaf_id))
    await writer.flush()
    reader = PostgresEntityStorage(database)
    await reader.load_raw_data(parent_id)
    assert reader.is_known(leaf_id)
    await reader.store_raw_data(node(ref=leaf_id))


async def test_type_tag_column_holds_the_type_id(database: Database) -> None:
    store = PostgresEntityStorage(database)
    entity_id = await store.store_raw_data({"$type": NODE_TYPE, "v": 1})
    await store.flush()
    async with database.transaction() as conn:
        rows = (await conn.execute(select(entities.c.cid, entities.c.type_tag))).all()
    assert {bytes(row.cid): row.type_tag for row in rows} == {entity_id.cid: NODE_TYPE}
    other = PostgresEntityStorage(database)
    assert await other.load_raw_data(entity_id) == {"$type": NODE_TYPE, "v": 1}


async def test_store_validation(database: Database) -> None:
    store = PostgresEntityStorage(database)
    with pytest.raises(InvalidEntityDataError):
        await store.store_raw_data({"no": "tag"})
    # An id this store has never seen, built without storing anything.
    unknown = EntityID(cid=codec.compute_cid(codec.encode(node(v=1))))
    assert not store.is_known(unknown)
    with pytest.raises(UnknownReferenceError):
        await store.store_raw_data(node(ref=unknown))
    assert store.pending_count == 0  # a rejected store buffers nothing


async def test_typed_array_round_trip(database: Database) -> None:
    store = PostgresEntityStorage(database)
    array = Array.from_records(
        [{"prompt": 0, "text": "a"}, {"prompt": 1, "text": "b"}],
        ("[prompt: int]", struct_of(text=str)),
    )
    bound = await store.store(array)
    await store.flush()
    other = PostgresEntityStorage(database)
    assert await other.load(bound) == array
    assert await other.load(bound.entity_id, as_type=Array[Any]) == array


@pytest.mark.parametrize("entry", ["async", "sync"])
async def test_an_array_holding_only_arrow_is_stored_as_the_same_entity(
    database: Database, entry: str
) -> None:
    store = PostgresEntityStorage(database)
    referenced = await store.store_raw_data(node(v=1))
    array = Array.from_records(
        [{"prompt": 0, "text": "a", "ref": referenced}, {"prompt": 1, "text": "b", "ref": None}],
        ("[prompt: int]", struct_of(text=str, ref=optional(IdSchema()))),
    )
    built = Array._from_arrow(array._arrow_table(), array.type)

    bound = await store.store(built) if entry == "async" else store.store_sync(built)
    await store.flush()

    assert bound.entity_id == array.content_id()
    assert await PostgresEntityStorage(database).load(bound) == array


async def test_load_raw_bytes(database: Database) -> None:
    store = PostgresEntityStorage(database)
    value = node(a=1, b=[2, 3], c=b"\x04")
    entity_id = await store.store_raw_data(value)
    expected = codec.encode(value)
    # Served from the pending buffer before any flush.
    assert await store.load_raw_bytes(entity_id) == (expected, "fxtr.builtin.testing.node")
    await store.flush()
    # Served from the database for a fresh instance.
    other = PostgresEntityStorage(database)
    assert await other.load_raw_bytes(entity_id) == (expected, "fxtr.builtin.testing.node")
    assert other.is_known(entity_id)
    # Missing entities are None, not an error.
    assert await other.load_raw_bytes(id_of(node(n="absent"))) is None


async def test_load_raw_bytes_many_keeps_the_order_asked(database: Database) -> None:
    store = PostgresEntityStorage(database)
    flushed = node(where="database")
    flushed_id = await store.store_raw_data(flushed)
    await store.flush()
    pending = node(where="pending")
    pending_id = await store.store_raw_data(pending)
    absent_id = id_of(node(where="nowhere"))
    tag = "fxtr.builtin.testing.node"

    results = await store.load_raw_bytes_many([pending_id, absent_id, flushed_id, flushed_id])

    assert results == [
        (codec.encode(pending), tag),
        None,
        (codec.encode(flushed), tag),
        (codec.encode(flushed), tag),
    ]
    assert await store.load_raw_bytes_many([]) == []


async def test_flush_in_a_transaction_that_rolls_back_keeps_entities_pending(
    database: Database,
) -> None:
    store = PostgresEntityStorage(database)
    entity_id = await store.store_raw_data(node(kept="pending"))
    with pytest.raises(RuntimeError):
        async with database.transaction() as tx:
            await store.flush(tx)
            raise RuntimeError("abort")
    assert store.pending_count == 1
    assert store.is_known(entity_id)
    assert not PostgresEntityStorage(database).is_known(entity_id)
    # Confirming in a transaction defers the bookkeeping too.
    reader = PostgresEntityStorage(database)
    writer = PostgresEntityStorage(database)
    known_id = await writer.store_raw_data(node(kept="known"))
    await writer.flush()
    with pytest.raises(RuntimeError):
        async with database.transaction() as tx:
            assert await reader.confirm_known([known_id], tx) == {known_id}
            raise RuntimeError("abort")
    assert not reader.is_known(known_id)
    async with database.transaction() as tx:
        assert await reader.confirm_known([known_id], tx) == {known_id}
        assert not reader.is_known(known_id)
    assert reader.is_known(known_id)
    # A later flush lands it.
    async with database.transaction() as tx:
        await store.flush(tx)
        assert store.pending_count == 1  # bookkeeping waits for the commit
    assert store.pending_count == 0
    assert await PostgresEntityStorage(database).load_raw_data(entity_id) == node(kept="pending")


# ---- shared inputs of mapped steps ----


async def store_and_flush(database: Database, value: FxtrDataValue) -> EntityID:
    """Store a value through a store of its own, and commit it."""
    writer = PostgresEntityStorage(database)
    entity_id = await writer.store_raw_data(value)
    await writer.flush()
    return entity_id


def a_store(database: Database, table: SharedInputsOfMappedSteps) -> PostgresEntityStorage:
    """A new entity store that reads the table."""
    return PostgresEntityStorage(database, shared_inputs_of_mapped_steps=table)


async def a_table_with(database: Database, *shared_inputs: EntityID) -> SharedInputsOfMappedSteps:
    """A table with one mapped step, whose shared inputs are the given entities."""
    loaded = await PostgresEntityStorage(database).load_raw_bytes_many(shared_inputs)
    table = SharedInputsOfMappedSteps()
    table.add_mapped_step(
        "step",
        {
            entity_id.cid: entity
            for entity_id, entity in zip(shared_inputs, loaded, strict=True)
            if entity is not None
        },
    )
    return table


async def test_a_shared_input_is_loaded_with_no_statement(database: Database) -> None:
    writer = PostgresEntityStorage(database)
    child = await writer.store_raw_data(node(name="child"))
    value = node(name="shared", child=child)
    entity_id = await writer.store_raw_data(value)
    await writer.flush()
    table = await a_table_with(database, entity_id)
    queries = entity_queries(database)
    store = a_store(database, table)
    assert not store.is_known(entity_id)
    assert await store.load_raw_data(entity_id) == value
    assert queries == []
    # A load from the table confirms what a load from the database confirms.
    assert store.is_known(entity_id)
    assert store.is_known(child)


async def test_an_entity_that_is_not_shared_is_read_by_every_load(database: Database) -> None:
    shared = await store_and_flush(database, node(name="shared"))
    entity_id = await store_and_flush(database, node(name="not shared"))
    table = await a_table_with(database, shared)
    queries = entity_queries(database)
    for _ in range(3):
        await a_store(database, table).load_raw_data(entity_id)
    assert queried_cids(queries) == [entity_id.cid] * 3
    assert table.get(entity_id.cid) is None


async def test_a_store_without_the_table_reads_every_load(database: Database) -> None:
    entity_id = await store_and_flush(database, node(name="shared"))
    queries = entity_queries(database)
    for _ in range(3):
        await PostgresEntityStorage(database).load_raw_data(entity_id)
    assert queried_cids(queries) == [entity_id.cid] * 3


async def test_a_load_of_many_reads_only_what_the_table_does_not_have(
    database: Database,
) -> None:
    shared = await store_and_flush(database, node(name="shared"))
    other = await store_and_flush(database, node(name="other"))
    missing = id_of(node(name="missing"))
    table = await a_table_with(database, shared)
    queries = entity_queries(database)
    store = a_store(database, table)
    pending = await store.store_raw_data(node(name="pending"))
    loaded = await store.load_raw_bytes_many([other, shared, missing, pending, shared])
    assert [None if each is None else codec.decode(each[0]) for each in loaded] == [
        node(name="other"),
        node(name="shared"),
        None,
        node(name="pending"),
        node(name="shared"),
    ]
    assert sorted(queried_cids(queries)) == sorted([other.cid, missing.cid])
    assert store.is_known(shared)


async def a_shared_input_with_a_reference(database: Database) -> tuple[EntityID, EntityID]:
    """Store a shared input that refers to one entity, and commit both.

    Returns:
        The shared input, and the entity that the shared input refers to.
    """
    writer = PostgresEntityStorage(database)
    child = await writer.store_raw_data(node(name="child"))
    parent = await writer.store_raw_data(node(name="shared", child=child))
    await writer.flush()
    return parent, child


async def test_the_entity_that_a_shared_input_refers_to_is_read_once(database: Database) -> None:
    """A step call loads a shared input, and then the entity that the input refers to. The
    first call reads that entity from the database, and gives the table the bytes."""
    parent, child = await a_shared_input_with_a_reference(database)
    unrelated = await store_and_flush(database, node(name="unrelated"))
    table = await a_table_with(database, parent)
    queries = entity_queries(database)
    for _ in range(3):
        store = a_store(database, table)
        await store.load_raw_data(parent)
        assert await store.load_raw_data(child) == node(name="child")
        await store.load_raw_data(unrelated)
    read = queried_cids(queries)
    assert read.count(parent.cid) == 0 and read.count(child.cid) == 1
    assert read.count(unrelated.cid) == 3  # no shared input refers to this entity
    table.remove_mapped_step("step")
    assert len(table) == 0


async def test_a_read_in_a_transaction_that_rolls_back_gives_the_table_nothing(
    database: Database,
) -> None:
    parent, child = await a_shared_input_with_a_reference(database)
    table = await a_table_with(database, parent)
    with pytest.raises(RuntimeError):
        async with database.transaction() as tx:
            await a_store(database, table).load_raw_data(child, tx)
            raise RuntimeError("abort")
    assert table.get(child.cid) is None
    # A read in a transaction that commits gives the bytes at the commit, not before.
    async with database.transaction() as tx:
        await a_store(database, table).load_raw_data(child, tx)
        assert table.get(child.cid) is None
    assert table.get(child.cid) is not None


# ---- grouped reads ----


@asynccontextmanager
async def running_grouped_reads(database: Database) -> AsyncIterator[GroupedEntityReads]:
    """A ``GroupedEntityReads`` over the database, with its ``run`` in a task for as long as the
    block lasts."""
    grouped = GroupedEntityReads(database)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(grouped.run)
        await anyio.wait_all_tasks_blocked()  # ``run`` is now waiting for a load
        yield grouped
        tasks.cancel_scope.cancel()


def hold_the_first_read(monkeypatch: pytest.MonkeyPatch) -> tuple[anyio.Event, anyio.Event]:
    """Make the first read of the ``entities`` table wait.

    Returns:
        Two events. The first is set when the first read has started. The test sets the second
        to let that read go on.
    """
    started, go_on = anyio.Event(), anyio.Event()
    read = entities_module._read_entities  # pyright: ignore[reportPrivateUsage]

    async def held(tx: Any, cids: Any) -> Any:
        if not started.is_set():
            started.set()
            await go_on.wait()
        return await read(tx, cids)

    monkeypatch.setattr(entities_module, "_read_entities", held)
    return started, go_on


async def load_each(
    database: Database,
    entity_ids: list[EntityID],
    loaded: dict[EntityID, Any],
    *,
    grouped_reads: GroupedEntityReads | None = None,
) -> None:
    """Load each entity through a store of its own, all at the same moment. Record each value, or
    the error of a load that failed."""

    async def one(entity_id: EntityID) -> None:
        store = PostgresEntityStorage(database, grouped_reads=grouped_reads)
        try:
            loaded[entity_id] = await store.load_raw_data(entity_id)
        except EntityNotFoundError as error:
            loaded[entity_id] = error

    async with anyio.create_task_group() as tasks:
        for entity_id in entity_ids:
            tasks.start_soon(one, entity_id)


async def test_loads_at_the_same_moment_share_one_query(database: Database) -> None:
    ids = [await store_and_flush(database, node(index=index)) for index in range(6)]
    queries = entity_queries(database)
    loaded: dict[EntityID, Any] = {}
    async with running_grouped_reads(database) as grouped:
        await load_each(database, ids, loaded, grouped_reads=grouped)
    assert loaded == {entity_id: node(index=index) for index, entity_id in enumerate(ids)}
    assert [len(query) for query in queries] == [6]
    assert sorted(queried_cids(queries)) == sorted(entity_id.cid for entity_id in ids)


async def test_loads_that_arrive_during_a_read_share_the_next_read(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [await store_and_flush(database, node(index=index)) for index in range(4)]
    started, go_on = hold_the_first_read(monkeypatch)
    queries = entity_queries(database)
    loaded: dict[EntityID, Any] = {}
    async with running_grouped_reads(database) as grouped, anyio.create_task_group() as tasks:
        tasks.start_soon(partial(load_each, database, ids[:1], loaded, grouped_reads=grouped))
        await started.wait()  # the first load is being read, alone
        tasks.start_soon(partial(load_each, database, ids[1:], loaded, grouped_reads=grouped))
        await anyio.wait_all_tasks_blocked()
        go_on.set()
    assert loaded == {entity_id: node(index=index) for index, entity_id in enumerate(ids)}
    assert [len(query) for query in queries] == [1, 3]


async def test_without_grouped_reads_each_load_is_a_query(database: Database) -> None:
    ids = [await store_and_flush(database, node(index=index)) for index in range(6)]
    queries = entity_queries(database)
    await load_each(database, ids, {})
    assert [len(query) for query in queries] == [1] * 6


async def test_loads_of_one_entity_at_the_same_moment_read_the_entity_once(
    database: Database,
) -> None:
    first = await store_and_flush(database, node(name="first"))
    shared = await store_and_flush(database, node(name="shared"))
    queries = entity_queries(database)
    async with running_grouped_reads(database) as grouped:
        await load_each(database, [first, *([shared] * 5)], {}, grouped_reads=grouped)
    assert [sorted(query) for query in queries] == [sorted([first.cid, shared.cid])]


async def test_a_missing_entity_fails_only_its_own_load(database: Database) -> None:
    ids = [await store_and_flush(database, node(index=index)) for index in range(3)]
    missing = id_of(node(name="missing"))
    loaded: dict[EntityID, Any] = {}
    async with running_grouped_reads(database) as grouped:
        await load_each(database, [*ids, missing], loaded, grouped_reads=grouped)
    assert isinstance(loaded.pop(missing), EntityNotFoundError)
    assert loaded == {entity_id: node(index=index) for index, entity_id in enumerate(ids)}


async def test_a_load_in_a_transaction_of_the_caller_is_not_grouped(database: Database) -> None:
    async with running_grouped_reads(database) as grouped:
        writer = PostgresEntityStorage(database, grouped_reads=grouped)
        entity_id = await writer.store_raw_data(node(name="uncommitted"))
        async with database.transaction() as tx:
            await writer.flush(tx)
            # Only this transaction can see the row. A grouped read is in another transaction,
            # and would not find the entity.
            reader = PostgresEntityStorage(database, grouped_reads=grouped)
            value = await reader.load_raw_data(entity_id, tx)
    assert value == node(name="uncommitted")


async def test_a_load_of_many_ids_is_not_grouped(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = PostgresEntityStorage(database)
    ids = [
        await writer.store_raw_data(node(index=index))
        for index in range(MAX_IDS_PER_GROUPED_LOAD + 1)
    ]
    await writer.flush()
    async with running_grouped_reads(database) as grouped:
        grouped_loads: list[int] = []
        read = grouped.read

        async def counted(cids: Any) -> Any:
            grouped_loads.append(len(cids))
            return await read(cids)

        monkeypatch.setattr(grouped, "read", counted)
        store = PostgresEntityStorage(database, grouped_reads=grouped)
        assert len(await store.load_raw_data_many(ids)) == len(ids)
        assert grouped_loads == []
        # A load at the limit is grouped.
        store = PostgresEntityStorage(database, grouped_reads=grouped)
        await store.load_raw_data_many(ids[:MAX_IDS_PER_GROUPED_LOAD])
        assert grouped_loads == [MAX_IDS_PER_GROUPED_LOAD]


async def test_a_grouped_read_gives_the_table_what_a_shared_input_refers_to(
    database: Database,
) -> None:
    parent, child = await a_shared_input_with_a_reference(database)
    table = await a_table_with(database, parent)
    queries = entity_queries(database)
    async with running_grouped_reads(database) as grouped:
        for _ in range(3):
            store = PostgresEntityStorage(
                database, grouped_reads=grouped, shared_inputs_of_mapped_steps=table
            )
            await store.load_raw_data(child)
    assert queried_cids(queries) == [child.cid]


async def test_a_load_reads_alone_while_the_grouped_reads_do_not_run(database: Database) -> None:
    entity_id = await store_and_flush(database, node(name="alone"))
    grouped = GroupedEntityReads(database)  # ``run`` is never started
    store = PostgresEntityStorage(database, grouped_reads=grouped)
    with anyio.fail_after(10):
        assert await store.load_raw_data(entity_id) == node(name="alone")


async def test_loads_that_wait_when_the_grouped_reads_stop_read_alone(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One load is being read and two more wait when ``run`` is cancelled. Each of the three
    then reads in a transaction of its own, and gets its entity."""
    ids = [await store_and_flush(database, node(index=index)) for index in range(3)]
    started, go_on = hold_the_first_read(monkeypatch)
    loaded: dict[EntityID, Any] = {}
    grouped = GroupedEntityReads(database)
    with anyio.fail_after(10):
        async with anyio.create_task_group() as loads:
            async with anyio.create_task_group() as worker:
                worker.start_soon(grouped.run)
                await anyio.wait_all_tasks_blocked()
                loads.start_soon(
                    partial(load_each, database, ids[:1], loaded, grouped_reads=grouped)
                )
                await started.wait()
                loads.start_soon(
                    partial(load_each, database, ids[1:], loaded, grouped_reads=grouped)
                )
                await anyio.wait_all_tasks_blocked()
                worker.cancel_scope.cancel()
            go_on.set()
    assert loaded == {entity_id: node(index=index) for index, entity_id in enumerate(ids)}


async def test_a_cancelled_load_leaves_and_the_others_are_read(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [await store_and_flush(database, node(index=index)) for index in range(3)]
    started, go_on = hold_the_first_read(monkeypatch)
    queries = entity_queries(database)
    loaded: dict[EntityID, Any] = {}
    leaving = anyio.CancelScope()

    async def load_and_leave() -> None:
        with leaving:
            await load_each(database, ids[1:2], loaded, grouped_reads=grouped)

    with anyio.fail_after(10):
        async with running_grouped_reads(database) as grouped, anyio.create_task_group() as tasks:
            tasks.start_soon(partial(load_each, database, ids[:1], loaded, grouped_reads=grouped))
            await started.wait()
            tasks.start_soon(load_and_leave)
            tasks.start_soon(partial(load_each, database, ids[2:], loaded, grouped_reads=grouped))
            await anyio.wait_all_tasks_blocked()
            leaving.cancel()
            await anyio.wait_all_tasks_blocked()
            go_on.set()
    assert loaded == {ids[0]: node(index=0), ids[2]: node(index=2)}
    assert queries == [[ids[0].cid], [ids[2].cid]]


# ---- flushing several entity stores together ----


async def test_flush_entity_stores_writes_what_every_store_holds(database: Database) -> None:
    """Two entity stores hold an entity each and an entity in common. One call writes all three,
    and each store then counts its own entities as stored."""
    first, second = PostgresEntityStorage(database), PostgresEntityStorage(database)
    shared = await first.store_raw_data(node(name="shared"))
    assert await second.store_raw_data(node(name="shared")) == shared
    own_first = await first.store_raw_data(node(name="first"))
    own_second = await second.store_raw_data(node(name="second"))
    async with database.transaction() as tx:
        await flush_entity_stores(tx, [first, second])
        assert first._pending and second._pending  # pyright: ignore[reportPrivateUsage]
    assert not first._pending and not second._pending  # pyright: ignore[reportPrivateUsage]
    reader = PostgresEntityStorage(database)
    for entity_id in (shared, own_first, own_second):
        assert await reader.load_raw_data(entity_id) is not None
    assert first.is_known(own_first) and not first.is_known(own_second)


async def test_flush_entity_stores_that_rolls_back_leaves_every_entity_pending(
    database: Database,
) -> None:
    first, second = PostgresEntityStorage(database), PostgresEntityStorage(database)
    await first.store_raw_data(node(name="first"))
    await second.store_raw_data(node(name="second"))
    with pytest.raises(RuntimeError):
        async with database.transaction() as tx:
            await flush_entity_stores(tx, [first, second])
            raise RuntimeError("roll back")
    assert len(first._pending) == 1 and len(second._pending) == 1  # pyright: ignore[reportPrivateUsage]
    async with database.transaction() as tx:
        assert (await tx.execute(select(entities.c.cid))).all() == []
