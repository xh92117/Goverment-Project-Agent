"""Private numeric history survives restarts without changing live diagnostics."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.gateway import deps, internal_auth
from app.gateway.auth.config import AuthConfig
from app.gateway.auth.jwt import create_access_token
from app.gateway.auth.local_provider import LocalAuthProvider
from app.gateway.auth.models import User
from app.gateway.auth.repositories.sqlite import SQLiteUserRepository
from app.gateway.auth_middleware import AuthMiddleware
from app.gateway.routers import diagnostics as router
from deerflow.persistence.user.model import UserRow
from deerflow.runtime import diagnostics
from deerflow.runtime.diagnostics_history import RuntimeDiagnosticsHistory
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge


def wait_until(check, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for the diagnostic sampler")


class ObservedSource:
    """Observe real sampler calls without replacing its scheduler or storage."""

    def __init__(self):
        self.registry = diagnostics.RuntimeDiagnostics()
        self.lock = threading.Lock()
        self.calls = 0
        self.thread_ids = set()
        self.active = 0
        self.max_active = 0

    def snapshot(self):
        with self.lock:
            self.calls += 1
            self.thread_ids.add(threading.get_ident())
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            self.registry.record("budget.model.admitted")
            return self.registry.snapshot()
        finally:
            with self.lock:
                self.active -= 1


@asynccontextmanager
async def authenticated_app(path, monkeypatch, *, auth_enabled=True, history=None):
    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", str(auth_enabled).lower())
    monkeypatch.setattr("app.gateway.config._gateway_config", None)
    monkeypatch.setattr("app.gateway.auth.config._auth_config", AuthConfig(
        jwt_secret="offline-history-test-secret-minimum-32-characters"))
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(UserRow.__table__.create)
        users = SQLiteUserRepository(async_sessionmaker(engine, expire_on_commit=False))
        monkeypatch.setattr(deps, "get_local_provider", lambda: LocalAuthProvider(users))
        accounts = {}
        for role in ("admin", "user"):
            accounts[role] = await users.create_user(User(email=f"private-{role}", system_role=role))
        app = FastAPI()
        app.include_router(router.router)
        app.add_middleware(AuthMiddleware, enforce_local_auth=auth_enabled)
        app.state.stream_bridge = MemoryStreamBridge(queue_maxsize=7)
        if history is not None:
            app.state.runtime_diagnostics_history = history
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://offline.test") as client:
            yield client, accounts
    finally:
        await engine.dispose()


def cookie(user, **kwargs):
    token = create_access_token(str(user.id), token_version=user.token_version, **kwargs)
    return {"Cookie": f"access_token={token}"}


@pytest.mark.anyio
async def test_periodic_sampling_stops_and_final_snapshot_is_saved(tmp_path):
    source = ObservedSource()
    history = RuntimeDiagnosticsHistory(tmp_path, source, interval_seconds=0.03)
    history.start()
    try:
        wait_until(lambda: len(history.read()["items"]) >= 3)
        before = source.calls
        await history.close()
        saved = history.read()
        assert source.calls > before
        assert saved["items"][0]["snapshot"]["metrics"]["budget.model.admitted"]["last"] == 1
        assert saved["items"][0]["snapshot"]["metrics"]["budget.model.admitted"]["sum"] == source.calls
        assert len(source.thread_ids) == 1 and source.max_active == 1
        assert not any(thread.ident in source.thread_ids and thread.is_alive() for thread in threading.enumerate())
        calls = source.calls
        await asyncio.sleep(0.06)
        assert source.calls == calls
    finally:
        await history.close()


@pytest.mark.anyio
async def test_concurrent_start_has_one_daemon_sampler(tmp_path):
    source = ObservedSource()
    history = RuntimeDiagnosticsHistory(tmp_path, source, interval_seconds=0.03)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: history.start(), range(12)))
        wait_until(lambda: source.calls >= 3)
        sampled = [thread for thread in threading.enumerate() if thread.ident in source.thread_ids]
        assert len(sampled) == 1 and sampled[0].daemon
    finally:
        await history.close()
    assert source.max_active == 1 and len(source.thread_ids) == 1


def test_two_real_processes_keep_history_and_reset_live_counters(tmp_path):
    script = """
import asyncio, json, sys, time
from pathlib import Path
from deerflow.runtime.diagnostics import RuntimeDiagnostics
from deerflow.runtime.diagnostics_history import RuntimeDiagnosticsHistory
source = RuntimeDiagnostics()
if int(sys.argv[2]):
    source.record('budget.model.admitted', int(sys.argv[2]))
history = RuntimeDiagnosticsHistory(Path(sys.argv[1]), source, interval_seconds=0.02)
history.start()
deadline = time.monotonic() + 3
while time.monotonic() < deadline and not history.read()['items']:
    time.sleep(0.01)
asyncio.run(history.close())
print(json.dumps({'live': source.snapshot(), 'history': history.read()}))
"""
    first = subprocess.run([sys.executable, "-c", script, str(tmp_path), "13"],
                           capture_output=True, text=True, timeout=15, check=True)
    second = subprocess.run([sys.executable, "-c", script, str(tmp_path), "0"],
                            capture_output=True, text=True, timeout=15, check=True)
    one, two = json.loads(first.stdout), json.loads(second.stdout)
    assert one["live"]["metrics"]["budget.model.admitted"]["sum"] == 13
    assert two["live"]["metrics"]["budget.model.admitted"]["sum"] == 0
    assert one["live"]["started_at"] != two["live"]["started_at"]
    records = two["history"]["items"]
    assert records[0]["snapshot"]["metrics"]["budget.model.admitted"]["sum"] == 0
    assert any(item["snapshot"]["metrics"]["budget.model.admitted"]["sum"] == 13 for item in records)
    assert {item["snapshot"]["started_at"] for item in records} == {
        one["live"]["started_at"], two["live"]["started_at"]}


@pytest.mark.anyio
@pytest.mark.parametrize("identity,status,auth_enabled", [
    ("anonymous", 401, True), ("user", 403, True), ("admin", 200, True),
    ("admin", 401, False), ("internal", 403, True), ("internal", 403, False),
    ("expired", 401, True), ("replaced", 401, True), ("missing", 401, True),
])
async def test_history_real_cookie_authentication(tmp_path, monkeypatch, identity, status, auth_enabled):
    source = diagnostics.RuntimeDiagnostics()
    source.record("snapshot.new_content_bytes", 13)
    history = RuntimeDiagnosticsHistory(tmp_path / "history", source, interval_seconds=60)
    history.start()
    wait_until(lambda: history.read()["items"])
    await history.close()
    monkeypatch.setattr(internal_auth, "_INTERNAL_AUTH_TOKEN", "offline-internal-token")
    async with authenticated_app(tmp_path / "users.db", monkeypatch,
                                 auth_enabled=auth_enabled, history=history) as (client, accounts):
        if identity == "internal":
            headers = {internal_auth.INTERNAL_AUTH_HEADER_NAME: "offline-internal-token",
                       internal_auth.INTERNAL_CALLER_HEADER_NAME: "channels"}
        elif identity == "expired":
            headers = cookie(accounts["admin"], expires_delta=timedelta(seconds=-1))
        elif identity == "replaced":
            token = create_access_token(str(accounts["admin"].id), token_version=1)
            headers = {"Cookie": f"access_token={token}"}
        elif identity == "missing":
            headers = {"Cookie": f"access_token={create_access_token(str(uuid4()))}"}
        else:
            headers = cookie(accounts[identity]) if identity in accounts else {}
        response = await client.get("/api/diagnostics/runtime/history", headers=headers)
        assert response.status_code == status
        if identity in {"user", "admin"} and auth_enabled:
            assert response.headers["cache-control"] == "no-store"
        if status == 200:
            body = response.json()
            assert body["scope"] == "history" and body["storage"] == "available"
            assert body["items"][0]["snapshot"]["metrics"]["snapshot.new_content_bytes"]["last"] == 13
            assert "stream" not in body["items"][0]["snapshot"]
            for user in accounts.values():
                assert str(user.id) not in response.text and user.email not in response.text
            assert "offline-internal-token" not in response.text


@pytest.mark.anyio
async def test_live_http_shape_and_source_remain_unchanged(tmp_path, monkeypatch):
    source = diagnostics.RuntimeDiagnostics()
    source.record("context.input_used", 81)
    monkeypatch.setattr(router, "registry", source)
    before = source.snapshot()
    history = RuntimeDiagnosticsHistory(tmp_path / "history", source, interval_seconds=0.02)
    history.start()
    wait_until(lambda: len(history.read()["items"]) >= 2)
    await history.close()
    async with authenticated_app(tmp_path / "users.db", monkeypatch, history=history) as (client, accounts):
        response = await client.get("/api/diagnostics/runtime", headers=cookie(accounts["admin"]))
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        body = response.json()
        assert set(body) == {"scope", "reset_on", "started_at", "uptime_seconds", "metrics", "stream"}
        assert body["scope"] == "process" and body["reset_on"] == "process_restart"
        assert body["metrics"] == before["metrics"] and body["started_at"] == before["started_at"]
        assert body["stream"] == {"available": True, "kind": "retained_event_log", "streams": 0,
                                  "retained_events": 0, "per_run_limit": 7}
        saved = (await client.get("/api/diagnostics/runtime/history", headers=cookie(accounts["admin"]))).json()
        assert all(item["snapshot"]["metrics"] == before["metrics"] for item in saved["items"])
    assert source.snapshot()["metrics"] == before["metrics"]


@pytest.mark.anyio
async def test_missing_history_store_is_safe_and_query_limits_are_enforced(tmp_path, monkeypatch):
    async with authenticated_app(tmp_path / "users.db", monkeypatch) as (client, accounts):
        headers = cookie(accounts["admin"])
        response = await client.get("/api/diagnostics/runtime/history", headers=headers)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json()["storage"] == "unavailable" and response.json()["items"] == []
        assert response.json()["next_before_id"] is None
        assert str(tmp_path) not in response.text
        for params in ({"limit": 0}, {"limit": 101}, {"limit": "true"}, {"limit": 1.5},
                       {"before_id": 0}, {"before_id": "../private"}, {"before_id": 2**63}):
            assert (await client.get("/api/diagnostics/runtime/history", headers=headers, params=params)).status_code == 422


@pytest.mark.anyio
async def test_keyset_pages_ignore_newer_insertions(tmp_path):
    source = ObservedSource()
    history = RuntimeDiagnosticsHistory(tmp_path, source, interval_seconds=0.02, max_samples=100)
    history.start()
    try:
        wait_until(lambda: len(history.read()["items"]) >= 6)
        first = history.read(limit=2)
        assert len(first["items"]) == 2 and first["next_before_id"] == first["items"][-1]["id"]
        previous_calls = source.calls
        wait_until(lambda: source.calls >= previous_calls + 3)
        second = history.read(limit=2, before_id=first["next_before_id"])
        assert len(second["items"]) == 2
        assert all(item["id"] < first["next_before_id"] for item in second["items"])
        assert {item["id"] for item in first["items"]}.isdisjoint(item["id"] for item in second["items"])
        rest = history.read(limit=100, before_id=second["next_before_id"])
        assert rest["next_before_id"] is None
        assert [item["id"] for item in rest["items"]] == sorted((item["id"] for item in rest["items"]), reverse=True)
    finally:
        await history.close()


@pytest.mark.anyio
async def test_count_retention_is_enforced_in_database(tmp_path):
    source = ObservedSource()
    history = RuntimeDiagnosticsHistory(tmp_path, source, interval_seconds=0.015, max_samples=3)
    history.start()
    try:
        wait_until(lambda: source.calls >= 8)
    finally:
        await history.close()
    result = history.read(limit=100)
    assert len(result["items"]) == 3
    assert result["items"][0]["snapshot"]["metrics"]["budget.model.admitted"]["sum"] == source.calls
    with sqlite3.connect(tmp_path / "runtime.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM runtime_diagnostic_samples").fetchone()[0] == 3


@pytest.mark.anyio
async def test_expired_samples_are_hidden_and_pruned_after_restart(tmp_path):
    source = diagnostics.RuntimeDiagnostics()
    history = RuntimeDiagnosticsHistory(tmp_path, source, interval_seconds=60, max_age_seconds=60)
    history.start()
    wait_until(lambda: history.read()["items"])
    await history.close()
    with sqlite3.connect(tmp_path / "runtime.sqlite3") as connection:
        connection.execute("UPDATE runtime_diagnostic_samples SET captured_epoch=0, captured_at='1970-01-01T00:00:00+00:00'")
    fresh = RuntimeDiagnosticsHistory(tmp_path, diagnostics.RuntimeDiagnostics(), interval_seconds=60, max_age_seconds=60)
    assert fresh.read()["items"] == []
    fresh.start()
    wait_until(lambda: fresh.read()["items"])
    await fresh.close()
    with sqlite3.connect(tmp_path / "runtime.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM runtime_diagnostic_samples WHERE captured_epoch=0").fetchone()[0] == 0
    assert all(datetime.fromisoformat(item["captured_at"]) > datetime.now(UTC) - timedelta(seconds=60)
               for item in fresh.read()["items"])


@pytest.mark.anyio
@pytest.mark.parametrize("damage", ["extra_content", "metric_label", "nonfinite", "oversized"])
async def test_untrusted_snapshot_never_reaches_disk_or_http_history(tmp_path, damage):
    payload = diagnostics.RuntimeDiagnostics().snapshot()
    if damage == "extra_content":
        payload["private-user/path/body"] = "private-payload"
    elif damage == "metric_label":
        payload["metrics"]["private-user/path/body"] = {"count": 1, "sum": 2, "max": 2, "last": 2, "saturated": False}
    elif damage == "nonfinite":
        payload["metrics"]["context.input_used"]["sum"] = float("nan")
    else:
        payload["started_at"] = "private-payload" * 2000

    class MalformedSource:
        def snapshot(self):
            return payload

    history = RuntimeDiagnosticsHistory(tmp_path, MalformedSource(), interval_seconds=0.02)
    history.start()
    await asyncio.sleep(0.05)
    await history.close()
    result = history.read()
    assert result["items"] == []
    encoded = json.dumps(result, allow_nan=False)
    assert "private-user" not in encoded and "private-payload" not in encoded
    database = tmp_path / "runtime.sqlite3"
    if database.is_file():
        assert b"private-payload" not in database.read_bytes() and b"private-user" not in database.read_bytes()


@pytest.mark.anyio
async def test_malformed_persisted_rows_are_not_returned(tmp_path):
    history = RuntimeDiagnosticsHistory(tmp_path, diagnostics.RuntimeDiagnostics(), interval_seconds=60)
    history.start()
    wait_until(lambda: history.read()["items"])
    await history.close()
    now = datetime.now(UTC)
    payload = json.dumps({"private-user/path/body": "private-payload"})
    with sqlite3.connect(tmp_path / "runtime.sqlite3") as connection:
        connection.execute("INSERT INTO runtime_diagnostic_samples(captured_at,captured_epoch,payload) VALUES(?,?,?)",
                           (now.isoformat(), now.timestamp(), payload))
        connection.execute("INSERT INTO runtime_diagnostic_samples(captured_at,captured_epoch,payload) VALUES(?,?,?)",
                           (now.isoformat(), now.timestamp(), "private-payload" * 2000))
        connection.execute("INSERT INTO runtime_diagnostic_samples(captured_at,captured_epoch,payload) VALUES(?,?,?)",
                           (now.isoformat(), now.timestamp(), "[" * 1200 + "0" + "]" * 1200))
        connection.execute("INSERT INTO runtime_diagnostic_samples(captured_at,captured_epoch,payload) VALUES(?,?,?)",
                           (now.isoformat(), "private-epoch" * 2000, payload))
    result = history.read(limit=100)
    assert len(result["items"]) == 2
    assert all(set(item["snapshot"]["metrics"]) == diagnostics.METRIC_NAMES for item in result["items"])
    assert "private" not in json.dumps(result, allow_nan=False)


@pytest.mark.anyio
@pytest.mark.parametrize("damage", ["corrupt_database", "directory_is_file"])
async def test_storage_failures_leave_live_results_and_cancellation_unchanged(tmp_path, monkeypatch, caplog, damage):
    directory = tmp_path / "history"
    if damage == "corrupt_database":
        directory.mkdir()
        (directory / "runtime.sqlite3").write_bytes(b"private-path: not a database")
    else:
        directory.write_bytes(b"private-path")
    source = diagnostics.RuntimeDiagnostics()
    monkeypatch.setattr(diagnostics, "registry", source)
    history = RuntimeDiagnosticsHistory(directory, source, interval_seconds=0.02)
    history.start()

    @diagnostics.measured_async("snapshot.save")
    async def work():
        return "kept"

    @diagnostics.measured_async("snapshot.save")
    async def waiting():
        await asyncio.Event().wait()

    try:
        assert await work() == "kept"
        task = asyncio.create_task(waiting())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        result = history.read()
        assert result["storage"] == "unavailable" and result["items"] == []
        assert source.snapshot()["metrics"]["snapshot.save.succeeded"]["sum"] == 1
        assert source.snapshot()["metrics"]["snapshot.save.failed"]["sum"] == 1
        assert "private-path" not in json.dumps(result) and "private-path" not in caplog.text
    finally:
        await history.close()


@pytest.mark.anyio
async def test_locked_history_is_bounded_and_independent_of_application_orm(tmp_path, monkeypatch):
    source = diagnostics.RuntimeDiagnostics()
    monkeypatch.setattr(diagnostics, "registry", source)
    history = RuntimeDiagnosticsHistory(tmp_path, source, interval_seconds=60)
    history.start()
    wait_until(lambda: history.read()["items"])
    await history.close()
    before = source.snapshot()["metrics"]
    blocked = RuntimeDiagnosticsHistory(tmp_path, source, interval_seconds=0.02, join_timeout_seconds=0.15)
    connection = sqlite3.connect(tmp_path / "runtime.sqlite3", timeout=0.1)
    try:
        connection.execute("BEGIN EXCLUSIVE")
        blocked.start()
        started = time.monotonic()
        result = blocked.read()
        await blocked.close()
        assert time.monotonic() - started < 1.5
        assert result["storage"] == "unavailable"
        assert source.snapshot()["metrics"] == before
    finally:
        connection.rollback()
        connection.close()
        await blocked.close()
    assert source.snapshot()["metrics"] == before


@pytest.mark.anyio
async def test_close_cancellation_propagates_while_sampler_is_blocked(tmp_path):
    entered, release = threading.Event(), threading.Event()

    class BlockedSource:
        def snapshot(self):
            entered.set()
            release.wait(timeout=3)
            return diagnostics.RuntimeDiagnostics().snapshot()

    history = RuntimeDiagnosticsHistory(tmp_path, BlockedSource(), interval_seconds=60, join_timeout_seconds=0.15)
    history.start()
    assert entered.wait(timeout=1)
    task = asyncio.create_task(history.close())
    await asyncio.sleep(0.02)
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=0.5)
    finally:
        release.set()
        await history.close()


@pytest.mark.anyio
async def test_shutdown_window_does_not_wait_for_unrelated_executor_queue(tmp_path):
    release, occupied = threading.Event(), threading.Event()
    executor = ThreadPoolExecutor(max_workers=1)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(executor)

    def unrelated_job():
        occupied.set()
        release.wait(timeout=3)

    job = loop.run_in_executor(None, unrelated_job)
    source = ObservedSource()
    history = RuntimeDiagnosticsHistory(tmp_path, source, interval_seconds=60, join_timeout_seconds=0.05)
    closing = None
    try:
        assert occupied.wait(timeout=1)
        history.start()
        wait_until(lambda: history.read()["items"])
        closing = asyncio.create_task(history.close())
        await asyncio.sleep(0.2)
        assert not any(thread.ident in source.thread_ids and thread.is_alive() for thread in threading.enumerate())
        assert not job.done(), "The unrelated executor job must still occupy its only worker"
        assert closing.done(), "Diagnostic shutdown must finish without waiting for the shared executor"
        await closing
    finally:
        release.set()
        await job
        if closing is not None:
            await closing
        else:
            await history.close()
        executor.shutdown()


def test_history_defaults_and_read_filters_are_bounded(tmp_path):
    history = RuntimeDiagnosticsHistory(tmp_path, diagnostics.RuntimeDiagnostics())
    result = history.read()
    assert result["sample_interval_seconds"] == 60
    assert result["max_samples"] == 10080 and result["max_age_seconds"] == 604800
    for limit in (0, 101, True, 1.5, "20"):
        with pytest.raises(ValueError):
            history.read(limit=limit)
    for cursor in (0, -1, True, 1.5, "1"):
        with pytest.raises(ValueError):
            history.read(before_id=cursor)


@pytest.mark.anyio
@pytest.mark.parametrize("link_kind", ["directory_symlink", "database_symlink", "database_hardlink"])
async def test_history_rejects_links_without_reading_or_rewriting_target(tmp_path, link_kind):
    target = tmp_path / "outside"
    target.mkdir()
    database = target / "runtime.sqlite3"
    database.write_bytes(b"private-outside-file")
    directory = tmp_path / "history"
    if link_kind == "directory_symlink":
        directory.symlink_to(target, target_is_directory=True)
    else:
        directory.mkdir()
        if link_kind == "database_symlink":
            (directory / "runtime.sqlite3").symlink_to(database)
        else:
            os.link(database, directory / "runtime.sqlite3")
    history = RuntimeDiagnosticsHistory(directory, diagnostics.RuntimeDiagnostics(), interval_seconds=0.02)
    try:
        history.start()
        await asyncio.sleep(0.05)
        result = history.read()
        assert result["storage"] == "unavailable" and result["items"] == []
        assert "private" not in json.dumps(result)
    finally:
        await history.close()
    assert database.read_bytes() == b"private-outside-file"


@pytest.mark.anyio
async def test_created_history_files_are_regular_and_private_on_posix(tmp_path):
    directory = tmp_path / "history"
    history = RuntimeDiagnosticsHistory(directory, diagnostics.RuntimeDiagnostics(), interval_seconds=60)
    try:
        history.start()
        wait_until(lambda: history.read()["items"])
    finally:
        await history.close()
    database = directory / "runtime.sqlite3"
    assert directory.is_dir() and database.is_file() and not database.is_symlink()
    assert database.stat().st_nlink == 1
    if os.name != "nt":
        assert directory.stat().st_mode & 0o777 == 0o700
        assert database.stat().st_mode & 0o777 == 0o600
        assert database.stat().st_uid == os.geteuid()


@pytest.mark.anyio
@pytest.mark.parametrize("failure_phase", ["constructor", "start", "close"])
@pytest.mark.parametrize("business_result", ["success", "failure", "cancelled"])
async def test_gateway_history_failures_and_logging_preserve_business(tmp_path, monkeypatch, failure_phase, business_result):
    from app.gateway import app as gateway_app
    from deerflow.runtime import diagnostics_history

    events = []

    class FailingHistory:
        def __init__(self, directory, source):
            events.append("constructor")
            assert directory == tmp_path / "diagnostics"
            if failure_phase == "constructor":
                raise OSError("private-diagnostic-path")

        def start(self):
            events.append("start")
            if failure_phase == "start":
                raise OSError("private-diagnostic-path")

        async def close(self):
            events.append("close")
            if failure_phase == "close":
                raise OSError("private-diagnostic-path")

    def failed_logging(*args, **kwargs):
        raise RuntimeError("private-log-failure")

    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: SimpleNamespace(base_dir=tmp_path))
    monkeypatch.setattr(diagnostics_history, "RuntimeDiagnosticsHistory", FailingHistory)
    monkeypatch.setattr(gateway_app.logger, "warning", failed_logging)
    app = FastAPI()
    original = ValueError("original-business-failure") if business_result == "failure" else asyncio.CancelledError("original-cancellation")

    async def work():
        async with gateway_app._runtime_diagnostics_history(app):
            events.append("business")
            if business_result != "success":
                raise original
            return 17

    if business_result == "success":
        assert await work() == 17
    else:
        with pytest.raises(type(original)) as caught:
            await work()
        assert caught.value is original
    assert events == (["constructor", "business"] if failure_phase == "constructor"
                      else ["constructor", "start", "business", "close"])


@pytest.mark.anyio
async def test_gateway_runtime_startup_failure_closes_diagnostic_history(tmp_path, monkeypatch):
    from app.gateway import app as gateway_app
    from deerflow.runtime import diagnostics_history

    events = []
    original = ValueError("original-runtime-startup-failure")

    class History:
        def __init__(self, directory, source):
            assert directory == tmp_path / "diagnostics"

        def start(self):
            events.append("history.start")

        async def close(self):
            events.append("history.close")

    @asynccontextmanager
    async def failed_runtime(app, config):
        events.append("runtime.enter")
        raise original
        yield  # pragma: no cover -- context never opens after failed startup

    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: SimpleNamespace(base_dir=tmp_path))
    monkeypatch.setattr("deerflow.config.business_config.legacy_declaration_enabled", lambda: False)
    monkeypatch.setattr(gateway_app, "initialize_agent_from_template", lambda *args, **kwargs: False)
    monkeypatch.setattr(gateway_app, "get_app_config", lambda: SimpleNamespace(model_extra={}, log_level="INFO"))
    monkeypatch.setattr(gateway_app, "get_gateway_config", lambda: SimpleNamespace(host="offline", port=0))
    monkeypatch.setattr(gateway_app, "apply_logging_level", lambda *_: None)
    monkeypatch.setattr(gateway_app, "validate_internal_auth_configuration", lambda *_: None)
    monkeypatch.setattr("app.ndt.configuration.validate_ndt_assets", lambda *_, **__: None)
    monkeypatch.setattr("deerflow.agents.memory.prompt.warm_tiktoken_cache", lambda: True)
    monkeypatch.setattr(diagnostics_history, "RuntimeDiagnosticsHistory", History)
    monkeypatch.setattr(gateway_app, "langgraph_runtime", failed_runtime)
    with pytest.raises(ValueError) as caught:
        async with gateway_app.lifespan(FastAPI()):
            raise AssertionError("Business lifespan opened after failed runtime initialization")
    assert caught.value is original
    assert events == ["history.start", "runtime.enter", "history.close"]

