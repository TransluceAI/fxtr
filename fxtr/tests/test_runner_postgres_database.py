"""The runner's Postgres connection: transactions, rollback, and schema isolation."""

from __future__ import annotations

from typing import Any

import anyio
import pytest

pytest.importorskip("sqlalchemy")

from sqlalchemy import event, text  # noqa: E402
from sqlalchemy.util import await_only  # noqa: E402

from fxtr.runner.postgres.database import Database  # noqa: E402

pytestmark = pytest.mark.anyio


def test_pg_schema_names_are_validated() -> None:
    with pytest.raises(ValueError):
        Database("postgresql+asyncpg://x@localhost/x", pg_schema='bad"name')
    with pytest.raises(ValueError):
        Database("postgresql+asyncpg://x@localhost/x", pg_schema="1abc")


async def test_transaction_commits_on_exit(database: Database) -> None:
    async with database.transaction() as conn:
        await conn.execute(text("CREATE TABLE things (id int PRIMARY KEY, name text)"))
        await conn.execute(text("INSERT INTO things VALUES (1, 'one')"))
    async with database.transaction() as conn:
        rows = (await conn.execute(text("SELECT id, name FROM things"))).all()
    assert [tuple(r) for r in rows] == [(1, "one")]


async def test_transaction_rolls_back_on_error(database: Database) -> None:
    async with database.transaction() as conn:
        await conn.execute(text("CREATE TABLE things (id int PRIMARY KEY)"))
    with pytest.raises(RuntimeError):
        async with database.transaction() as conn:
            await conn.execute(text("INSERT INTO things VALUES (1)"))
            raise RuntimeError("abort")
    async with database.transaction() as conn:
        count = (await conn.execute(text("SELECT count(*) FROM things"))).scalar_one()
    assert count == 0


async def test_tables_live_in_the_named_pg_schema(database: Database) -> None:
    """Unqualified names resolve in the database's Postgres schema, so two databases on different
    schemas do not see each other's tables."""
    async with database.transaction() as conn:
        await conn.execute(text("CREATE TABLE things (id int PRIMARY KEY)"))
        # Resolve the unqualified name through the connection's search_path (the pg_schema), so
        # this sees only this database's table however many other schemas hold a 'things'.
        query = (
            "SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE c.oid = to_regclass('things')"
        )
        schema = (await conn.execute(text(query))).scalar_one()
    assert schema == database.pg_schema
    async with Database(database.url, pg_schema=f"{database.pg_schema}_other") as other:
        await other.create_schema()
        try:
            async with other.transaction() as conn:
                exists = (await conn.execute(text("SELECT to_regclass('things')"))).scalar_one()
            assert exists is None
        finally:
            await other.drop_schema()


async def test_on_commit_runs_only_after_a_commit(database: Database) -> None:
    ran: list[str] = []
    async with database.transaction() as tx:
        tx.on_commit(lambda: ran.append("first"))
        tx.on_commit(lambda: ran.append("second"))
        assert ran == []
    assert ran == ["first", "second"]
    with pytest.raises(RuntimeError):
        async with database.transaction() as tx:
            tx.on_commit(lambda: ran.append("rolled back"))
            raise RuntimeError("abort")
    assert ran == ["first", "second"]


async def test_drop_schema_evicts_a_lingering_transaction(database: Database) -> None:
    """A transaction left open on the schema's tables (an interrupted task, a client never
    closed) would block the drop indefinitely; the drop terminates it first and bounds its wait.
    Uses a second instance on the same schema, as a separate process would."""
    other = Database(database.url, pg_schema=database.pg_schema)
    lingering = other.transaction()
    tx = await lingering.__aenter__()
    await tx.execute(
        text("INSERT INTO jobs (id, workflow_name, root) VALUES (gen_random_uuid(), 'wf', 'root')")
    )
    try:
        with anyio.fail_after(10):
            await database.drop_schema(lock_timeout="2s")
    finally:
        # The lingering connection was terminated by the drop; its exit only errors.
        with anyio.move_on_after(5):
            try:
                await lingering.__aexit__(None, None, None)
            except Exception:
                pass
        await other.dispose()
    # The schema is gone (the fixture's own drop then finds nothing).
    async with database.transaction() as tx2:
        row = (
            await tx2.execute(
                text("SELECT 1 FROM information_schema.schemata WHERE schema_name = :s"),
                {"s": database.pg_schema},
            )
        ).first()
    assert row is None


async def test_many_topics_share_one_event_and_wake_all_matching_waiters() -> None:
    async with Database("postgresql+asyncpg://unused@localhost/unused") as db:
        results: list[bool] = []

        async def many() -> None:
            results.append(await db.wait_for_any((f"key/{i}" for i in range(10000)), 5))

        async def one() -> None:
            results.append(await db.wait_for("key/9999", 5))

        async with anyio.create_task_group() as tg:
            tg.start_soon(many)
            await anyio.wait_all_tasks_blocked()
            assert len(set.union(*db._wakes.values())) == 1
            tg.start_soon(one)
            await anyio.wait_all_tasks_blocked()
            db.wake("unrelated")
            assert results == []
            db.wake("key/9999")
        assert results == [True, True]
        assert db._wakes == {}


async def test_topic_waits_release_subscriptions_on_timeout_and_cancellation() -> None:
    async with Database("postgresql+asyncpg://unused@localhost/unused") as db:
        assert not await db.wait_for_any(["a", "b", "a"], 0.001)
        assert db._wakes == {}
        async with anyio.create_task_group() as tg:
            tg.start_soon(db.wait_for_any, ["a", "b"], 5)
            await anyio.wait_all_tasks_blocked()
            assert set(db._wakes) == {"a", "b"}
            tg.cancel_scope.cancel()
        assert db._wakes == {}


async def test_cancelled_wait_does_not_remove_another_waiters_subscription() -> None:
    async with Database("postgresql+asyncpg://unused@localhost/unused") as db:
        scope = anyio.CancelScope()
        result: list[bool] = []

        async def cancelled() -> None:
            with scope:
                await db.wait_for("shared", 5)

        async def survivor() -> None:
            result.append(await db.wait_for_any(["shared", "other"], 5))

        async with anyio.create_task_group() as tg:
            tg.start_soon(cancelled)
            tg.start_soon(survivor)
            await anyio.wait_all_tasks_blocked()
            scope.cancel()
            await anyio.wait_all_tasks_blocked()
            assert len(db._wakes["shared"]) == 1
            db.wake("shared")
        assert result == [True]
        assert db._wakes == {}


async def test_a_subscription_returns_the_topics_woken_since_its_last_wait() -> None:
    async with Database("postgresql+asyncpg://unused@localhost/unused") as db:
        subscription = db.subscribe()
        subscription.add("a")
        subscription.add("b")
        subscription.add("a")
        # A wake between two waits is kept for the next, which returns at once.
        db.wake("a")
        db.wake("unrelated")
        assert await subscription.wait(anyio.Event(), 5) == {"a"}
        # Nothing woke, and nothing else set the event: a timeout.
        assert await subscription.wait(anyio.Event(), 0.001) is None
        # The topics stay subscribed from one wait to the next; a discarded one no longer wakes.
        subscription.discard("b")
        subscription.discard("b")
        db.wake("b")
        db.wake("a")
        assert await subscription.wait(anyio.Event(), 5) == {"a"}
        subscription.close()
        assert db._subscriptions == {}
        db.wake("a")
        assert await subscription.wait(anyio.Event(), 0.001) is None


async def test_a_waiting_subscription_ends_on_a_wake_or_on_its_event() -> None:
    async with Database("postgresql+asyncpg://unused@localhost/unused") as db:
        subscription, other = db.subscribe(), db.subscribe()
        subscription.add("shared")
        other.add("shared")
        results: list[set[str] | None] = []
        event = anyio.Event()

        async def waiter() -> None:
            results.append(await subscription.wait(event, 5))

        async with anyio.create_task_group() as tg:
            tg.start_soon(waiter)
            await anyio.wait_all_tasks_blocked()
            db.wake("shared")  # sets the waiter's event, which the caller shares
            assert event.is_set()
        assert results == [{"shared"}]
        # Whatever else sets the event ends the wait too, with no topic to report.
        event = anyio.Event()
        async with anyio.create_task_group() as tg:
            tg.start_soon(waiter)
            await anyio.wait_all_tasks_blocked()
            event.set()
        assert results == [{"shared"}, set()]
        # The other subscription was woken by the same wake, and a cancelled wait loses nothing.
        async with anyio.create_task_group() as tg:
            tg.start_soon(waiter)
            await anyio.wait_all_tasks_blocked()
            tg.cancel_scope.cancel()
        db.wake("shared")
        assert await other.wait(anyio.Event(), 5) == {"shared"}
        assert await subscription.wait(anyio.Event(), 5) == {"shared"}


async def test_a_transaction_cancelled_while_connecting_finishes_and_gives_the_connection_back(
    database: Database,
) -> None:
    """A cancel that arrives while the pool is opening a connection waits for the connection to
    open, then rolls back and returns it, rather than interrupting the connect. An interrupted
    asyncpg connect can leave a connection behind for the garbage collector, whose late failure
    surfaces in whatever task runs next."""
    async with Database(database.url, pg_schema=database.pg_schema) as other:
        connecting, release = anyio.Event(), anyio.Event()

        def hold_the_connect(*_: Any) -> None:  # runs in SQLAlchemy's greenlet, so it may await
            connecting.set()
            await_only(release.wait())

        event.listen(other.engine.sync_engine, "do_connect", hold_the_connect)
        entered = False

        async def open_one() -> None:
            nonlocal entered
            async with other.transaction():
                entered = True

        async with anyio.create_task_group() as tg:
            tg.start_soon(open_one)
            await connecting.wait()
            tg.cancel_scope.cancel()
            release.set()
        assert not entered
        pool = other.engine.pool
        assert (pool.checkedout(), pool.checkedin()) == (0, 1)  # type: ignore[attr-defined]


# ---- the pool pings a connection only when it has been idle ----


def one_connection(database: Database, **kwargs: Any) -> Database:
    """A second ``Database`` on the fixture's schema whose pool holds one connection, so that
    every transaction of a test gets the same connection unless the pool replaces it."""
    return Database(
        database.url, pg_schema=database.pg_schema, pool_size=1, max_overflow=0, **kwargs
    )


def count_pings(database: Database, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count the pings that a ``Database``'s pool runs, in the returned list's one item."""
    dialect = database.engine.sync_engine.dialect
    do_ping = dialect.do_ping
    count = [0]

    def counted(dbapi_connection: Any) -> bool:
        count[0] += 1
        return do_ping(dbapi_connection)

    monkeypatch.setattr(dialect, "do_ping", counted)
    return count


async def backend_pid(database: Database) -> int:
    """Run one transaction, and give the ID of the Postgres session that served it."""
    async with database.transaction() as tx:
        return (await tx.execute(text("SELECT pg_backend_pid()"))).scalar_one()


async def terminate_backend(database: Database, session: int) -> None:
    """End a Postgres session from the server's side, as a restart or a proxy does."""
    async with database.transaction() as tx:
        await tx.execute(text("SELECT pg_terminate_backend(:session)"), {"session": session})


async def test_a_connection_used_a_moment_ago_is_not_pinged(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with one_connection(database) as pooled:
        pings = count_pings(pooled, monkeypatch)
        first = await backend_pid(pooled)
        second = await backend_pid(pooled)
    assert first == second
    assert pings[0] == 0


async def test_an_idle_connection_is_pinged_and_a_dead_one_is_replaced(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with one_connection(database, ping_after_idle_seconds=0.05) as pooled:
        pings = count_pings(pooled, monkeypatch)
        first = await backend_pid(pooled)
        await anyio.sleep(0.1)
        second = await backend_pid(pooled)
        assert first == second and pings[0] == 1  # idle and alive: pinged, and kept
        await terminate_backend(database, second)
        await anyio.sleep(0.1)
        third = await backend_pid(pooled)  # idle and dead: replaced, and no error
    assert third != second
