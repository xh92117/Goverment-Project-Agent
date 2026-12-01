"""Content-free diagnostics retain numeric observations without changing work."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.gateway import deps, internal_auth
from app.gateway.auth_middleware import AuthMiddleware
from app.gateway.routers import diagnostics as diagnostics_router
from app.ndt.approval_store import ApprovalConflict, ApprovalStore
from app.ndt.migrations import ensure_schema
from deerflow.agents.context_budget import emit_context_budget
from deerflow.agents.middlewares.tool_call_budget_middleware import ToolCallBudgetMiddleware
from deerflow.config.stream_bridge_config import StreamBridgeConfig
from deerflow.runtime import diagnostics
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge


@pytest.fixture
def registry(monkeypatch):
    value = diagnostics.RuntimeDiagnostics()
    monkeypatch.setattr(diagnostics, "registry", value)
    monkeypatch.setattr(diagnostics_router, "registry", value)
    return value


def test_registry_has_fixed_numeric_bounded_samples(registry):
    for invalid in (-1, float("inf"), float("nan"), True, "private-content", {}):
        registry.record("snapshot.new_content_bytes", invalid)
    registry.record("private-user/path/body", 1)
    registry.record("snapshot.new_content_bytes", 3)
    registry.record("snapshot.new_content_bytes", 5)
    saved = registry.snapshot()
    assert set(saved["metrics"]) == diagnostics.METRIC_NAMES
    assert saved["metrics"]["snapshot.new_content_bytes"] == {"count": 2, "sum": 8, "max": 5, "last": 5, "saturated": False}
    saved["metrics"]["snapshot.new_content_bytes"]["sum"] = 99
    assert registry.snapshot()["metrics"]["snapshot.new_content_bytes"]["sum"] == 8
    registry.record("snapshot.new_content_bytes", 1e19)
    assert registry.snapshot()["metrics"]["snapshot.new_content_bytes"]["saturated"] is True
    assert registry.snapshot()["metrics"]["snapshot.new_content_bytes"]["sum"] == 1e18
    assert "private" not in json.dumps(registry.snapshot(), allow_nan=False)
    assert saved["scope"] == "process" and saved["reset_on"] == "process_restart"
    assert saved["uptime_seconds"] >= 0


def test_registry_updates_are_thread_safe(registry):
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: registry.record("budget.model.admitted"), range(400)))
    assert registry.snapshot()["metrics"]["budget.model.admitted"]["sum"] == 400


@pytest.mark.parametrize("value", [0, -1, True, False, 1.5, "2", None])
def test_stream_buffer_rejects_invalid_sizes_at_config_and_constructor(value):
    with pytest.raises(ValidationError):
        StreamBridgeConfig(queue_maxsize=value)
    with pytest.raises(ValueError, match="positive integer"):
        MemoryStreamBridge(queue_maxsize=value)


@pytest.mark.parametrize("value", [1, 256, 4096])
def test_stream_buffer_accepts_positive_integer_sizes(value):
    config = StreamBridgeConfig(queue_maxsize=value)
    bridge = MemoryStreamBridge(queue_maxsize=config.queue_maxsize)
    assert bridge.diagnostics()["per_run_limit"] == value
    assert bridge.diagnostics()["retained_events"] == 0


@pytest.mark.anyio
async def test_metric_failure_does_not_change_results_or_cancellation(registry, monkeypatch):
    @diagnostics.measured_async("snapshot.save")
    async def work():
        return "kept"
    monkeypatch.setattr(registry, "record", MagicMock(side_effect=RuntimeError("private failure")))
    assert await work() == "kept"
    diagnostics.record_bytes("orm.json.serialized_bytes", "\ud800")
    event = asyncio.Event()
    @diagnostics.measured_async("snapshot.save")
    async def waiting():
        await event.wait()
    task = asyncio.create_task(waiting())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _app():
    app = FastAPI()
    app.include_router(diagnostics_router.router)
    return app


def _account(monkeypatch, role):
    from app.gateway import auth
    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", "true")
    monkeypatch.setattr(auth, "decode_token", lambda _: SimpleNamespace(sub="synthetic-user", ver=1))
    user = SimpleNamespace(id="synthetic-user", system_role=role, token_version=1)
    monkeypatch.setattr(deps, "get_local_provider", lambda: SimpleNamespace(get_user=AsyncMock(return_value=user)))


@pytest.mark.parametrize("role,status", [("user", 403), ("admin", 200)])
def test_only_authenticated_administrator_can_read(monkeypatch, registry, role, status):
    _account(monkeypatch, role)
    app = _app()
    app.state.stream_bridge = MemoryStreamBridge(queue_maxsize=3)
    diagnostics.record("snapshot.new_content_bytes", 13)
    with TestClient(app) as client:
        client.cookies.set("access_token", "synthetic-token")
        response = client.get("/api/diagnostics/runtime")
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    if status == 200:
        body = response.json()
        assert body["metrics"]["snapshot.new_content_bytes"]["last"] == 13
        assert body["stream"] == {"available": True, "kind": "retained_event_log", "streams": 0,
                                   "retained_events": 0, "per_run_limit": 3}
        assert "synthetic-user" not in response.text and "synthetic-token" not in response.text


@pytest.mark.parametrize("auth_enabled", ["true", "false"])
def test_no_auth_cookie_cannot_read(monkeypatch, auth_enabled):
    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", auth_enabled)
    with TestClient(_app()) as client:
        assert client.get("/api/diagnostics/runtime").status_code == 401


def test_auth_off_rejects_even_an_admin_cookie(monkeypatch):
    _account(monkeypatch, "admin")
    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", "false")
    with TestClient(_app()) as client:
        client.cookies.set("access_token", "synthetic-token")
        assert client.get("/api/diagnostics/runtime").status_code == 401


@pytest.mark.parametrize("auth_enabled", [True, False])
def test_internal_channels_cannot_read_server_diagnostics(monkeypatch, auth_enabled):
    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", str(auth_enabled).lower())
    monkeypatch.setattr(internal_auth, "_INTERNAL_AUTH_TOKEN", "temporary-channel-token")
    app = _app()
    app.add_middleware(AuthMiddleware, enforce_local_auth=auth_enabled)
    with TestClient(app) as client:
        result = client.get("/api/diagnostics/runtime", headers={internal_auth.INTERNAL_AUTH_HEADER_NAME: "temporary-channel-token",
                                                                internal_auth.INTERNAL_CALLER_HEADER_NAME: "channels"})
    assert result.status_code == 403


def test_context_observations_do_not_export_model_or_prompt(registry):
    emit_context_budget({"used_tokens": 84, "input_limit": 100, "count_method": "byte_upper_bound", "model_name": "private-model"})
    assert registry.snapshot()["metrics"]["context.pressure"]["sum"] == 0
    emit_context_budget({"used_tokens": 85, "input_limit": 100, "count_method": "byte_upper_bound"})
    values = registry.snapshot()["metrics"]
    assert values["context.input_used"]["last"] == 85
    assert values["context.pressure"]["sum"] == 1
    assert values["context.over_limit"]["sum"] == 0
    emit_context_budget({"used_tokens": 101, "input_limit": 100, "count_method": "model_estimate"})
    assert registry.snapshot()["metrics"]["context.over_limit"]["sum"] == 1
    assert "private-model" not in json.dumps(registry.snapshot())


def test_tool_budget_observes_admission_and_preserves_block(registry):
    limited = ToolCallBudgetMiddleware({"private-tool": 1})
    allowed = ToolCallRequest(tool_call={"name": "private-tool", "id": "one", "args": {}}, tool=None, state={"messages": []}, runtime=MagicMock())
    expected = ToolMessage(content="done", tool_call_id="one")
    assert limited.wrap_tool_call(allowed, lambda _: expected) is expected
    blocked = ToolCallRequest(tool_call={"name": "private-tool", "id": "two", "args": {}}, tool=None,
                              state={"messages": [ToolMessage(content="done", name="private-tool", tool_call_id="one")]}, runtime=MagicMock())
    handler = MagicMock()
    assert limited.wrap_tool_call(blocked, handler).status == "error"
    handler.assert_not_called()
    assert registry.snapshot()["metrics"]["tool_budget.admitted"]["sum"] == 1
    assert registry.snapshot()["metrics"]["tool_budget.blocked"]["sum"] == 1
    assert "private-tool" not in json.dumps(registry.snapshot())


@pytest.mark.anyio
async def test_stream_diagnostics_follow_eviction_lag_reopen_cleanup(registry):
    bridge = MemoryStreamBridge(queue_maxsize=2)
    await bridge.publish("private-run", "private-event", {"content": "private-body"})
    consumer = bridge.subscribe("private-run")
    first = await anext(consumer)
    for index in range(3):
        await bridge.publish("private-run", "event", index)
    assert bridge.diagnostics()["retained_events"] == 2
    assert (await anext(consumer)).data == 1
    late = bridge.subscribe("private-run", last_event_id=first.id)
    assert (await anext(late)).data == 1
    await bridge.publish("other", "event", 0)
    assert bridge.diagnostics()["retained_events"] == 3
    await bridge.publish_end("private-run")
    await bridge.begin_segment("private-run")
    await bridge.cleanup("private-run")
    assert bridge.diagnostics()["retained_events"] == 3
    await bridge.publish_end("private-run")
    await bridge.cleanup("private-run")
    assert bridge.diagnostics()["retained_events"] == 1
    await bridge.close()
    assert bridge.diagnostics()["retained_events"] == 0
    await consumer.aclose()
    await late.aclose()
    values = registry.snapshot()["metrics"]
    assert values["sse.evicted_events"]["sum"] == 2
    assert values["sse.subscriber_lag"]["sum"] == 1
    assert values["sse.replay_cursor_miss"]["sum"] == 1
    assert "private" not in json.dumps(registry.snapshot())


@pytest.mark.anyio
async def test_stream_close_does_not_count_a_detached_waiting_publisher():
    bridge = MemoryStreamBridge(queue_maxsize=2)
    stream = bridge._get_or_create_stream("run")
    await stream.condition.acquire()
    try:
        publisher = asyncio.create_task(bridge.publish("run", "event", "body"))
        await asyncio.sleep(0)
        await bridge.close()
    finally:
        stream.condition.release()
    await publisher
    assert bridge.diagnostics()["streams"] == 0
    assert bridge.diagnostics()["retained_events"] == 0


@pytest.mark.anyio
async def test_snapshot_metrics_record_committed_content_only(tmp_path, registry):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'metrics.db'}")
    try:
        await ensure_schema(engine)
        store = ApprovalStore(async_sessionmaker(engine, expire_on_commit=False), owner="private-owner", thread_id="private-thread",
                              project_id="private-project", run_id="private-run")
        runtime = {"research": {"version": 1, "tasks": {"task": {"evidence": {"source": {"content": "private-body"}}}}}}
        await store.save(config={"secret": "private-key"}, runtime=runtime)
        await store.save(config={}, runtime=runtime)
        with pytest.raises(ApprovalConflict):
            await store.save(config={}, runtime={"research": {"version": 2}})
        values = registry.snapshot()["metrics"]
        assert values["snapshot.save.succeeded"]["sum"] == 2
        assert values["snapshot.save.failed"]["sum"] == 1
        assert values["snapshot.save.duration_ms"]["count"] == 3
        assert values["snapshot.new_content_bytes"]["sum"] == len(b"private-body")
        assert values["snapshot.new_content_bytes"]["last"] == 0
        assert values["snapshot.new_content_count"]["sum"] == 1
        assert "private" not in json.dumps(registry.snapshot())
        assert (await store.snapshot())["runtime"] == runtime
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_snapshot_commit_failure_remains_failure_and_has_no_committed_byte_sample(tmp_path, registry):
    failure = RuntimeError("private database failure")
    class FailingSession(AsyncSession):
        async def commit(self):
            raise failure
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'failed.db'}")
    try:
        await ensure_schema(engine)
        store = ApprovalStore(async_sessionmaker(engine, class_=FailingSession), owner="owner", thread_id="thread", project_id="project", run_id="run")
        with pytest.raises(RuntimeError) as caught:
            await store.save(config={}, runtime={})
        assert caught.value is failure
        values = registry.snapshot()["metrics"]
        assert values["snapshot.save.failed"]["sum"] == 1
        assert values["snapshot.save.succeeded"]["sum"] == 0
        assert values["snapshot.new_content_bytes"]["count"] == 0
        assert await store.snapshot() is None
    finally:
        await engine.dispose()
