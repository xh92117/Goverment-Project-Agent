"""Real temporary SQLite writes and contention expose no SQL or parameters."""

import asyncio
import json
import sqlite3

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from deerflow.persistence import engine as persistence
from deerflow.runtime import diagnostics


@pytest.mark.anyio
async def test_concurrent_sqlite_read_then_write_transactions_do_not_lose_updates(tmp_path):
    await persistence.init_engine('sqlite', url=f"sqlite+aiosqlite:///{tmp_path / 'queued.db'}", sqlite_dir=str(tmp_path))
    try:
        engine = persistence.get_engine()
        async with engine.begin() as connection:
            await connection.execute(text('CREATE TABLE test_counter (value INTEGER NOT NULL)'))
            await connection.execute(text('INSERT INTO test_counter VALUES (0)'))

        async def increment():
            async with engine.begin() as connection:
                value = (await connection.execute(text('SELECT value FROM test_counter'))).scalar_one()
                await asyncio.sleep(0.002)  # Force overlapping read/then-write attempts.
                await connection.execute(text('UPDATE test_counter SET value=:value'), {'value': value + 1})

        await asyncio.gather(*(increment() for _ in range(24)))
        async with engine.connect() as connection:
            assert (await connection.execute(text('SELECT value FROM test_counter'))).scalar_one() == 24
    finally:
        await persistence.close_engine()


@pytest.mark.anyio
async def test_real_sqlite_write_and_busy_failure_keep_database_semantics(tmp_path, monkeypatch):
    registry = diagnostics.RuntimeDiagnostics()
    monkeypatch.setattr(diagnostics, "registry", registry)
    database = tmp_path / "private-path.db"
    await persistence.init_engine("sqlite", url=f"sqlite+aiosqlite:///{database}", sqlite_dir=str(tmp_path))
    try:
        engine = persistence.get_engine()
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE private_table (value TEXT)"))
            await connection.execute(text("INSERT INTO private_table VALUES (:value)"), {"value": "private-parameter"})
            assert (await connection.execute(text("SELECT value FROM private_table"))).scalar() == "private-parameter"
        before = registry.snapshot()["metrics"]["sqlite.write.duration_ms"]["count"]
        with sqlite3.connect(database) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            try:
                async with engine.connect() as connection:
                    await connection.execute(text("PRAGMA busy_timeout = 30"))
                    with pytest.raises(OperationalError):
                        await connection.execute(text("INSERT INTO private_table VALUES (:value)"), {"value": "blocked-private-parameter"})
            finally:
                blocker.rollback()
        values = registry.snapshot()["metrics"]
        assert values["sqlite.write.duration_ms"]["count"] == before + 1
        assert values["sqlite.write.duration_ms"]["max"] >= 15
        assert values["sqlite.write.failed"]["sum"] == 1
        assert values["sqlite.write.locked"]["sum"] == 1
        assert "private" not in json.dumps(registry.snapshot())
        async with engine.connect() as connection:
            assert (await connection.execute(text("SELECT COUNT(*) FROM private_table"))).scalar() == 1
    finally:
        await persistence.close_engine()


def test_json_measurement_reuses_serializer_and_never_changes_return(monkeypatch):
    registry = diagnostics.RuntimeDiagnostics()
    monkeypatch.setattr(diagnostics, "registry", registry)
    payload = {"private": "正文"}
    encoded = persistence._json_serializer(payload)
    assert json.loads(encoded) == payload
    assert registry.snapshot()["metrics"]["orm.json.serialized_bytes"]["last"] == len(encoded.encode())
    monkeypatch.setattr(registry, "record", lambda *args: (_ for _ in ()).throw(RuntimeError("private-failure")))
    assert persistence._json_serializer(payload) == encoded
