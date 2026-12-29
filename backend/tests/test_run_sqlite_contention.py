"""RunManager persistence under real, independent SQLite writer contention."""

import asyncio
import logging
import sqlite3
import time

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from deerflow.persistence.engine import close_engine, get_engine, get_session_factory, init_engine
from deerflow.persistence.run import RunRepository
from deerflow.runtime import RunManager, RunStatus
from deerflow.runtime.runs.manager import PersistenceRetryPolicy, _is_retryable_persistence_error


class ObservedRepository(RunRepository):
    def __init__(self, factory):
        self.sessions = []

        def tracked_factory():
            session = factory()
            self.sessions.append(session)
            return session

        super().__init__(tracked_factory)
        self.attempts = {"progress": 0, "completion": 0}
        self.failed = asyncio.Event()
        self.codes = []

    async def _observe(self, kind, operation, run_id, kwargs):
        self.attempts[kind] += 1
        try:
            return await operation(run_id, **kwargs)
        except OperationalError as error:
            self.codes.append(error.orig.sqlite_errorcode)
            self.failed.set()
            raise

    async def update_run_progress(self, run_id, **kwargs):
        return await self._observe("progress", super().update_run_progress, run_id, kwargs)

    async def update_run_completion(self, run_id, **kwargs):
        return await self._observe("completion", super().update_run_completion, run_id, kwargs)


@pytest.fixture
async def database(tmp_path):
    path = tmp_path / "runs.db"
    await init_engine("sqlite", url=f"sqlite+aiosqlite:///{path}", sqlite_dir=str(tmp_path))
    engine = get_engine()
    try:
        async with engine.connect() as connection:
            assert (await connection.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
            assert (await connection.execute(text("PRAGMA busy_timeout"))).scalar() == 5000

        # Exercise actual retries quickly; production retains its existing 5 s
        # driver timeout. This listener belongs only to the disposable test DB.
        @event.listens_for(engine.sync_engine, "connect")
        def short_test_timeout(connection, _record):
            cursor = connection.cursor()
            try:
                cursor.execute("PRAGMA busy_timeout=20")
            finally:
                cursor.close()

        await engine.dispose()
        repository = ObservedRepository(get_session_factory())
        yield path, engine, repository
    finally:
        await close_engine()


async def running_manager(repository, *, delay=0.03):
    manager = RunManager(
        store=repository,
        persistence_retry_policy=PersistenceRetryPolicy(max_attempts=3, initial_delay=delay, max_delay=delay),
    )
    record = await manager.create("thread", metadata={"project": "preserved"})
    await manager.set_status(record.run_id, RunStatus.running)
    repository.sessions.clear()
    return manager, record.run_id


def writer_lock(path):
    connection = sqlite3.connect(path, isolation_level=None, timeout=0.02)
    connection.execute("BEGIN IMMEDIATE")
    return connection


def usage(total=150):
    return {
        "total_input_tokens": total - 50,
        "total_output_tokens": 50,
        "total_tokens": total,
        "llm_call_count": 1,
        "message_count": 2,
        "last_ai_message": "final response",
        "token_usage_by_model": {"model-a": {"input_tokens": total - 50, "output_tokens": 50, "total_tokens": total}},
    }


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["progress", "completion"])
async def test_manager_retries_real_locked_write_and_preserves_model_usage(database, kind):
    path, _engine, repository = database
    manager, run_id = await running_manager(repository)
    operation = getattr(manager, f"update_run_{kind}")
    payload = usage()
    if kind == "completion":
        payload["status"] = "success"
    lock = writer_lock(path)
    try:
        task = asyncio.create_task(operation(run_id, **payload))
        await asyncio.wait_for(repository.failed.wait(), 2)
        lock.commit()
        await asyncio.wait_for(task, 2)
    finally:
        lock.close()
    assert repository.attempts[kind] == 2
    assert repository.codes[0] & 0xFF == sqlite3.SQLITE_BUSY
    assert len(repository.sessions) == 2
    assert repository.sessions[0] is not repository.sessions[1]
    assert all(not session.in_transaction() for session in repository.sessions)
    row = await repository.get(run_id)
    assert row["status"] == ("success" if kind == "completion" else "running")
    assert row["total_tokens"] == 150
    assert row["total_input_tokens"] == 100
    assert row["total_output_tokens"] == 50
    assert row["llm_call_count"] == 1
    assert row["message_count"] == 2
    assert row["last_ai_message"] == "final response"
    assert row["metadata"] == {"project": "preserved", "token_usage_by_model": payload["token_usage_by_model"]}


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["progress", "completion"])
async def test_manager_exhausts_bounded_real_lock_retries_without_partial_write(database, kind, caplog):
    path, _engine, repository = database
    manager, run_id = await running_manager(repository)
    lock = writer_lock(path)
    payload = usage()
    if kind == "completion":
        payload["status"] = "success"
    started = time.monotonic()
    try:
        with caplog.at_level(logging.WARNING):
            await asyncio.wait_for(getattr(manager, f"update_run_{kind}")(run_id, **payload), 2)
    finally:
        lock.close()
    assert time.monotonic() - started < 2
    assert repository.attempts[kind] == 3
    assert len(repository.sessions) == 3
    assert len({id(session) for session in repository.sessions}) == 3
    assert all(code & 0xFF == sqlite3.SQLITE_BUSY for code in repository.codes)
    assert f"Failed to persist run {kind}" in caplog.text
    row = await repository.get(run_id)
    assert row["status"] == "running"
    assert row["total_tokens"] == 0
    assert row["metadata"] == {"project": "preserved"}


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["progress", "completion"])
async def test_cancellation_during_real_lock_retry_delay_does_not_retry(database, kind):
    path, _engine, repository = database
    manager, run_id = await running_manager(repository, delay=5)
    payload = usage()
    if kind == "completion":
        payload["status"] = "success"
    lock = writer_lock(path)
    task = asyncio.create_task(getattr(manager, f"update_run_{kind}")(run_id, **payload))
    try:
        await asyncio.wait_for(repository.failed.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
    finally:
        lock.close()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert repository.attempts[kind] == 1
    row = await repository.get(run_id)
    assert row["status"] == "running"
    assert row["total_tokens"] == 0


@pytest.mark.anyio
async def test_late_progress_retry_cannot_replace_completed_usage(database):
    path, _engine, repository = database
    manager, run_id = await running_manager(repository, delay=0.1)
    lock = writer_lock(path)
    task = asyncio.create_task(manager.update_run_progress(run_id, **usage(100)))
    try:
        await asyncio.wait_for(repository.failed.wait(), 2)
        lock.commit()
        await manager.set_status(run_id, RunStatus.success)
        await manager.update_run_completion(run_id, status="success", **usage(150))
        await asyncio.wait_for(task, 2)
    finally:
        lock.close()
    assert repository.attempts["progress"] == 2
    row = await repository.get(run_id)
    assert row["status"] == "success"
    assert row["total_tokens"] == 150
    assert row["metadata"]["token_usage_by_model"] == usage(150)["token_usage_by_model"]


@pytest.mark.anyio
async def test_cancellation_during_sqlite_driver_wait_does_not_retry_or_commit(database):
    path, engine, repository = database
    manager, run_id = await running_manager(repository)
    async with engine.connect() as connection:
        await connection.execute(text("PRAGMA busy_timeout=150"))
    write_started = asyncio.Event()

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def started(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("UPDATE runs"):
            write_started.set()

    lock = writer_lock(path)
    task = asyncio.create_task(manager.update_run_progress(run_id, **usage()))
    try:
        await asyncio.wait_for(write_started.wait(), 2)
        await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
    finally:
        lock.close()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert repository.attempts["progress"] == 1
    row = await repository.get(run_id)
    assert row["status"] == "running"
    assert row["total_tokens"] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("first_write", ["progress", "completion"])
async def test_sql_running_condition_protects_stale_progress_read(database, first_write):
    path, engine, repository = database
    _manager, run_id = await running_manager(repository)
    locked = asyncio.Event()
    competing_write = asyncio.Event()
    competing_acquired = asyncio.Event()
    resume = asyncio.Event()

    class PausedFirstSession(AsyncSession):
        async def execute(self, statement, *args, **kwargs):
            result = await super().execute(statement, *args, **kwargs)
            if not locked.is_set():
                locked.set()
                await resume.wait()
            return result

    first = RunRepository(async_sessionmaker(engine, class_=PausedFirstSession, expire_on_commit=False))
    # Use an independent connection so the database lock, not the production
    # connection pool, serializes the two metadata merges in either order.
    competing_engine = create_async_engine(f"sqlite+aiosqlite:///{path}", connect_args={"timeout": 2})
    competing = RunRepository(async_sessionmaker(competing_engine, expire_on_commit=False))

    @event.listens_for(competing_engine.sync_engine, "before_cursor_execute")
    def started(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("UPDATE runs"):
            competing_write.set()

    @event.listens_for(competing_engine.sync_engine, "after_cursor_execute")
    def acquired(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("UPDATE runs"):
            competing_acquired.set()

    async def write(store, kind):
        if kind == "completion":
            return await store.update_run_completion(run_id, status="success", **usage(150))
        return await store.update_run_progress(run_id, **usage(100))

    task = asyncio.create_task(write(first, first_write))
    other = None
    try:
        await asyncio.wait_for(locked.wait(), 2)
        other = asyncio.create_task(write(competing, "completion" if first_write == "progress" else "progress"))
        await asyncio.wait_for(competing_write.wait(), 2)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(competing_acquired.wait(), 0.05)
        assert not other.done(), "The first metadata read must hold the database write lock"
        resume.set()
        await asyncio.wait_for(asyncio.gather(task, other), 2)
        assert competing_acquired.is_set()
    finally:
        resume.set()
        pending = [item for item in (task, other) if item is not None and not item.done()]
        for item in pending:
            item.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await competing_engine.dispose()
    row = await repository.get(run_id)
    assert row["status"] == "success"
    assert row["total_tokens"] == 150
    assert row["metadata"] == {"project": "preserved", "token_usage_by_model": usage(150)["token_usage_by_model"]}


def coded_sqlite_error(code):
    error = sqlite3.OperationalError("database is locked")
    if code is not None:
        error.sqlite_errorcode = code
    return error


class PostgreSQLLikeFailure(Exception):
    sqlite_errorcode = sqlite3.SQLITE_BUSY
    sqlstate = "40001"


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (coded_sqlite_error(sqlite3.SQLITE_BUSY), True),
        (coded_sqlite_error(sqlite3.SQLITE_LOCKED), True),
        (coded_sqlite_error(sqlite3.SQLITE_BUSY_SNAPSHOT), True),
        (coded_sqlite_error(sqlite3.SQLITE_LOCKED_SHAREDCACHE), True),
        (coded_sqlite_error(sqlite3.SQLITE_ERROR), False),
        (coded_sqlite_error(sqlite3.SQLITE_CONSTRAINT), False),
        (coded_sqlite_error(None), False),
        (coded_sqlite_error(True), False),
        (coded_sqlite_error("5"), False),
        (coded_sqlite_error(-251), False),
        (RuntimeError("database is locked"), False),
        (PostgreSQLLikeFailure("database is locked"), False),
        (asyncio.CancelledError(), False),
        (OperationalError("UPDATE", {}, RuntimeError("database table is locked")), False),
        (OperationalError("UPDATE", {}, coded_sqlite_error(sqlite3.SQLITE_BUSY_SNAPSHOT)), True),
    ],
)
def test_only_real_sqlite_error_types_and_lock_codes_are_retryable(error, retryable):
    assert _is_retryable_persistence_error(error) is retryable


def test_actual_extended_busy_snapshot_error_is_retryable(tmp_path):
    path = tmp_path / "snapshot.db"
    first = sqlite3.connect(path, isolation_level=None)
    second = sqlite3.connect(path, isolation_level=None)
    try:
        first.execute("PRAGMA journal_mode=WAL")
        first.execute("CREATE TABLE value (number INTEGER)")
        first.execute("INSERT INTO value VALUES (0)")
        first.execute("BEGIN")
        first.execute("SELECT * FROM value").fetchall()
        second.execute("UPDATE value SET number=1")
        with pytest.raises(sqlite3.OperationalError) as captured:
            first.execute("UPDATE value SET number=2")
        assert captured.value.sqlite_errorcode == sqlite3.SQLITE_BUSY_SNAPSHOT
        assert _is_retryable_persistence_error(OperationalError("UPDATE", {}, captured.value))
    finally:
        first.close()
        second.close()


def test_actual_sqlite_locked_error_is_retryable(tmp_path):
    connection = sqlite3.connect(tmp_path / "locked.db")
    cursor = None
    try:
        connection.execute("CREATE TABLE value (number INTEGER)")
        connection.executemany("INSERT INTO value VALUES (?)", [(1,), (2,)])
        cursor = connection.execute("SELECT * FROM value")
        cursor.fetchone()
        with pytest.raises(sqlite3.OperationalError) as captured:
            connection.execute("DROP TABLE value")
        assert captured.value.sqlite_errorcode == sqlite3.SQLITE_LOCKED
        assert _is_retryable_persistence_error(captured.value)
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def test_original_exception_chain_with_cycle_is_bounded():
    wrapper = OperationalError("UPDATE", {}, coded_sqlite_error(sqlite3.SQLITE_BUSY))
    wrapper.orig.__cause__ = wrapper
    assert _is_retryable_persistence_error(wrapper)
    permanent = RuntimeError("database is locked")
    permanent.__cause__ = permanent
    assert not _is_retryable_persistence_error(permanent)


@pytest.mark.anyio
@pytest.mark.parametrize("error", [RuntimeError("database is locked"), coded_sqlite_error(sqlite3.SQLITE_ERROR)])
async def test_manager_does_not_retry_non_lock_errors(error):
    manager = RunManager(persistence_retry_policy=PersistenceRetryPolicy(max_attempts=3, initial_delay=0))
    attempts = 0

    async def operation():
        nonlocal attempts
        attempts += 1
        raise error

    with pytest.raises(type(error)):
        await manager._call_store_with_retry("progress", "run", operation)
    assert attempts == 1
