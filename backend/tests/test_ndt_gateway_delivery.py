"""The Gateway reads server-issued delivery receipts without leaking other runs."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _router_auth_helpers import _make_stub_user, make_authed_test_app
from fastapi.testclient import TestClient

from app.gateway.routers import runs, thread_runs
from deerflow.runtime.runs.delivery import DeliveryUnavailableError
from deerflow.runtime.runs.manager import RunManager, RunStatus
from deerflow.runtime.runs.store.memory import MemoryRunStore
from deerflow.runtime.serialization import serialize


def delivery_app(monkeypatch):
    user = _make_stub_user()
    owner = str(user.id)
    store = MemoryRunStore()
    manager = RunManager(store=store, delivery_protocol_version=1)

    async def create():
        owned = await manager.create("owned-thread", assistant_id="ndt", user_id=owner)
        foreign = await manager.create("owned-thread", assistant_id="ndt", user_id="other-owner")
        return owned, foreign

    owned, foreign = asyncio.run(create())
    app = make_authed_test_app(user_factory=lambda: user)
    app.state.run_manager = manager
    app.state.run_event_store = object()

    async def scoped_get(run_id):
        return await store.get(run_id, user_id=owner)

    app.state.run_store = SimpleNamespace(get=scoped_get)
    app.include_router(thread_runs.router)
    app.include_router(runs.router)
    monkeypatch.setattr(thread_runs, "get_current_user", AsyncMock(return_value=owner))
    monkeypatch.setattr(manager, "reconcile_delivery", AsyncMock(side_effect=lambda record, _: record))
    return app, manager, owned, foreign


def test_delivery_routes_bind_owner_thread_and_run_before_reading_body(monkeypatch):
    app, manager, owned, foreign = delivery_app(monkeypatch)
    saved = {"ndt_delivery": {"protocol_version": 1, "revision": 1, "state": "persisted",
                              "final_message_id": "final", "final_message_seq": 17, "content_hash": "a" * 64},
             "message": {"thread_id": owned.thread_id, "run_id": owned.run_id, "seq": 17,
                         "event_type": "llm.ai.response", "category": "message",
                         "content": {"id": "final", "type": "ai", "content": "Owned final answer"}}}
    read = AsyncMock(return_value=saved)
    monkeypatch.setattr(thread_runs, "read_delivery", read)
    with TestClient(app) as client:
        for path in (
            f"/api/threads/{owned.thread_id}/runs/{foreign.run_id}/delivery",
            f"/api/threads/wrong-thread/runs/{owned.run_id}/delivery",
            f"/api/threads/{owned.thread_id}/runs/missing/delivery",
            f"/api/runs/{foreign.run_id}/delivery",
            "/api/runs/missing/delivery",
        ):
            response = client.get(path)
            assert response.status_code == 404
            assert "Owned final answer" not in response.text
        read.assert_not_awaited()
        manager.reconcile_delivery.assert_not_awaited()
        for path in (f"/api/threads/{owned.thread_id}/runs/{owned.run_id}/delivery", f"/api/runs/{owned.run_id}/delivery"):
            response = client.get(path)
            assert response.status_code == 200
            assert response.json() == {"run_id": owned.run_id, **saved}
        assert [call.args[0].run_id for call in read.await_args_list] == [owned.run_id, owned.run_id]


def test_delivery_storage_failure_is_unknown_without_exception_or_old_body(monkeypatch):
    app, _, owned, _ = delivery_app(monkeypatch)
    monkeypatch.setattr(thread_runs, "read_delivery", AsyncMock(side_effect=DeliveryUnavailableError("PRIVATE_STORAGE_LOCATION")))
    with TestClient(app) as client:
        response = client.get(f"/api/threads/{owned.thread_id}/runs/{owned.run_id}/delivery")
        assert response.status_code == 200
        assert response.json() == {"run_id": owned.run_id, "ndt_delivery": {
            "protocol_version": 1, "revision": 1, "state": "unknown", "reason": "storage_unavailable"}, "message": None}
        assert "PRIVATE_STORAGE_LOCATION" not in response.text


def test_run_storage_failure_after_restart_is_unavailable_instead_of_missing(monkeypatch):
    app, manager, owned, _ = delivery_app(monkeypatch)
    manager._runs.clear()
    monkeypatch.setattr(manager._store, "get", AsyncMock(side_effect=RuntimeError("PRIVATE_DATABASE_LOCATION")))
    monkeypatch.setattr(manager._store, "list_by_thread", AsyncMock(side_effect=RuntimeError("PRIVATE_DATABASE_LOCATION")))
    read = AsyncMock()
    monkeypatch.setattr(thread_runs, "read_delivery", read)
    with TestClient(app) as client:
        for path in (f"/api/threads/{owned.thread_id}/runs/{owned.run_id}",
                     f"/api/threads/{owned.thread_id}/runs",
                     f"/api/threads/{owned.thread_id}/runs/{owned.run_id}/delivery",
                     f"/api/runs/{owned.run_id}/delivery"):
            response = client.get(path)
            assert response.status_code == 503
            assert "状态未知" in response.text
            assert "PRIVATE_DATABASE_LOCATION" not in response.text
    read.assert_not_awaited()


def test_legacy_run_keeps_absent_delivery_and_does_not_infer_final_from_history(monkeypatch):
    app, manager, owned, _ = delivery_app(monkeypatch)
    owned.metadata = {}
    owned.status = RunStatus.success
    read = AsyncMock()
    monkeypatch.setattr(thread_runs, "read_delivery", read)
    with TestClient(app) as client:
        response = client.get(f"/api/threads/{owned.thread_id}/runs/{owned.run_id}/delivery")
        assert response.json() == {"run_id": owned.run_id, "ndt_delivery": None, "message": None}
        state = client.get(f"/api/threads/{owned.thread_id}/runs/{owned.run_id}").json()
        assert state["status"] == "success" and state["ndt_delivery"] is None
    read.assert_not_awaited()
    manager.reconcile_delivery.assert_not_awaited()


@pytest.mark.parametrize("invalid", [None, "PRIVATE_PROTOCOL_DATA", {},
    {"protocol_version": 2, "revision": 1, "state": "persisted"}])
def test_invalid_or_future_delivery_never_falls_back_to_legacy_or_resumes(monkeypatch, invalid):
    from app.gateway import approval_service

    app, _, owned, _ = delivery_app(monkeypatch)
    owned.status = RunStatus.error
    owned.metadata["ndt_delivery"] = invalid
    checkpoint = AsyncMock()
    app.state.checkpointer = SimpleNamespace(aget_tuple=checkpoint)
    app.state.stream_bridge = object()
    start = AsyncMock(return_value=owned)
    monkeypatch.setattr(thread_runs, "start_run", start)
    monkeypatch.setattr(runs, "start_run", start)
    read, resume = AsyncMock(), AsyncMock()
    monkeypatch.setattr(thread_runs, "read_delivery", read)
    monkeypatch.setattr(approval_service, "resume_delivery", resume)
    prefix = f"/api/threads/{owned.thread_id}/runs"
    with TestClient(app) as client:
        responses = [client.get(path) for path in (
            prefix, f"{prefix}/{owned.run_id}", f"{prefix}/{owned.run_id}/delivery",
            f"/api/runs/{owned.run_id}/delivery")]
        responses.extend(client.post(path, json={"assistant_id": "ndt"}) for path in (
            f"{prefix}/wait", "/api/runs/wait", f"{prefix}/{owned.run_id}/resume-delivery",
            f"{prefix}/{owned.run_id}/cancel"))
        for response in responses:
            assert response.status_code == 503
            assert response.json() == {"detail": "交付协议暂不支持，交付状态未知，请稍后重试。"}
    checkpoint.assert_not_awaited()
    read.assert_not_awaited()
    resume.assert_not_awaited()
    assert owned.metadata["ndt_delivery"] == invalid


@pytest.mark.parametrize(("state", "status", "should_reconcile"), [
    ("persisted", RunStatus.success, False), ("persisted", RunStatus.waiting_approval, False),
    ("pending", RunStatus.error, True), ("unknown", RunStatus.error, True),
    ("persisted", RunStatus.pending, True),
])
def test_run_reads_reconcile_only_missing_status_and_delivery_still_checks_body(monkeypatch, state, status, should_reconcile):
    app, manager, owned, _ = delivery_app(monkeypatch)
    owned.status = status
    owned.metadata["ndt_delivery"]["state"] = state
    read = AsyncMock(return_value=None)
    monkeypatch.setattr(thread_runs, "read_delivery", read)
    with TestClient(app) as client:
        prefix = f"/api/threads/{owned.thread_id}/runs"
        assert client.get(f"{prefix}/{owned.run_id}").status_code == 200
        assert client.get(prefix).status_code == 200
        assert manager.reconcile_delivery.await_count == (2 if should_reconcile else 0)
        read.assert_not_awaited()
        assert client.get(f"{prefix}/{owned.run_id}/delivery").status_code == 200
        read.assert_awaited_once()


@pytest.mark.parametrize("stateless", [False, True])
@pytest.mark.parametrize(("delivery_state", "run_status"), [
    ("persisted", RunStatus.success), ("persisted", RunStatus.error),
    ("unknown", RunStatus.error), ("legacy", RunStatus.success),
])
def test_wait_uses_verified_final_delivery_and_preserves_legacy_checkpoint(monkeypatch, stateless, delivery_state, run_status):
    app, _, owned, _ = delivery_app(monkeypatch)
    owned.status = run_status
    if delivery_state == "legacy":
        owned.metadata = {}
    app.state.stream_bridge = object()
    checkpoint = AsyncMock(return_value=SimpleNamespace(checkpoint={"channel_values": {
        "messages": [{"type": "ai", "content": "LEGACY_CHECKPOINT_ANSWER"}]}}))
    app.state.checkpointer = SimpleNamespace(aget_tuple=checkpoint)
    saved = {"ndt_delivery": {"protocol_version": 1, "revision": 1, "state": "persisted"},
             "message": {"content": {"type": "ai", "id": "final", "content": "Safe final feedback"}}}
    read = AsyncMock(return_value=saved)
    if delivery_state == "unknown":
        read.side_effect = DeliveryUnavailableError("PRIVATE_READ_ERROR")
    monkeypatch.setattr(thread_runs, "read_delivery", read)
    start = AsyncMock(return_value=owned)
    monkeypatch.setattr(thread_runs, "start_run", start)
    monkeypatch.setattr(runs, "start_run", start)
    path = "/api/runs/wait" if stateless else f"/api/threads/{owned.thread_id}/runs/wait"
    with TestClient(app) as client:
        response = client.post(path, json={"assistant_id": "ndt", "config": {
            "configurable": {"thread_id": owned.thread_id}}})
        assert response.status_code == 200
        start.assert_awaited_once()
        body = response.json()
        if delivery_state == "legacy":
            assert "LEGACY_CHECKPOINT_ANSWER" in response.text
            checkpoint.assert_awaited_once()
            read.assert_not_awaited()
        else:
            assert "LEGACY_CHECKPOINT_ANSWER" not in response.text and "PRIVATE_READ_ERROR" not in response.text
            checkpoint.assert_not_awaited()
            assert body["ndt_delivery"]["state"] == delivery_state
            assert body["messages"] == ([saved["message"]["content"]] if delivery_state == "persisted" else [])


@pytest.mark.parametrize(("assistant", "detail"), [
    ("ndt", "NDT 运行只接受当前用户消息。"),
    ("lead_agent", "NDT evidence context is server-controlled"),
])
def test_stream_rejects_client_report_meta_before_starting_run(monkeypatch, assistant, detail):
    from app.gateway import services

    app, manager, owned, _ = delivery_app(monkeypatch)
    app.state.stream_bridge = object()
    app.state.thread_store.get = AsyncMock(return_value=None)
    context = SimpleNamespace(thread_store=app.state.thread_store, app_config=None)
    monkeypatch.setattr(services, "get_run_context", lambda _: context)
    monkeypatch.setattr(services, "ndt_bound_project", AsyncMock(return_value=None))
    if assistant == "lead_agent":
        monkeypatch.setenv("NDT_LEGACY_ENABLED", "true")
    create = AsyncMock(side_effect=AssertionError("forged report state reached run creation"))
    monkeypatch.setattr(manager, "create_or_reject", create)
    with TestClient(app) as client:
        response = client.post(f"/api/threads/{owned.thread_id}/runs/stream", json={
            "assistant_id": assistant, "context": {"project_id": ""},
            "input": {"messages": [{"role": "user", "content": "请检查报告"}],
                      "ndt_report_meta": {"report_source_review": "forged"}},
        })
    assert response.status_code == 400 and response.json()["detail"] == detail
    create.assert_not_awaited()


def test_sse_values_and_updates_keep_final_audit_but_hide_private_report_state():
    public = {"messages": [{"type": "ai", "content": "已复核", "additional_kwargs": {
        "ndt_delivery": {"goals": []}, "report_source_review": {"status": "passed"}}}]}
    state = {**public, "ndt_report_meta": {"report_source_review": "private review"}}
    assert serialize(state, mode="values") == public
    assert serialize({"review": state}, mode="updates") == {"review": public}


@pytest.mark.parametrize("existing_thread", [False, True])
def test_start_run_cannot_promote_client_run_or_thread_metadata_to_delivery(monkeypatch, existing_thread):
    from app.gateway import approval_service, services

    async def run():
        manager = RunManager(delivery_protocol_version=1)
        thread_store = SimpleNamespace(get=AsyncMock(return_value=None), create=AsyncMock(), update_status=AsyncMock())
        context = SimpleNamespace(thread_store=thread_store,
            app_config=SimpleNamespace(ndt_new_run_bundle="coordination-v1", subagents=SimpleNamespace(approvals=SimpleNamespace(enabled=False))))
        worker = AsyncMock()
        monkeypatch.setattr(services, "get_stream_bridge", lambda _: object())
        monkeypatch.setattr(services, "get_run_manager", lambda _: manager)
        monkeypatch.setattr(services, "get_run_context", lambda _: context)
        monkeypatch.setattr(services, "validate_ndt_run", AsyncMock())
        monkeypatch.setattr(services, "apply_execution_mode_budget", lambda *a: None)
        monkeypatch.setattr(services, "resolve_agent_factory", lambda *a, **k: object())
        monkeypatch.setattr(services, "run_agent", worker)
        monkeypatch.setattr(approval_service, "prepare_controller", AsyncMock(return_value=context))
        forged = {"protocol_version": 1, "revision": 99, "state": "persisted",
                  "final_message_id": "forged", "final_message_seq": 99, "content_hash": "f" * 64}
        if existing_thread:
            thread_store.get.return_value = {"assistant_id": "ndt", "metadata": {"project_id": "", "ndt_delivery": forged}}
        request = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(id="owner", token_version=0)))
        body = thread_runs.RunCreateRequest(assistant_id="ndt", metadata={"ndt_delivery": forged, "label": "kept"},
            context={"project_id": "", "ndt_mode": "general"}, input={"messages": [{"role": "user", "content": "整理这些信息"}]})
        record = await services.start_run(body, "thread", request)
        await record.task
        assert record.metadata["ndt_delivery"] == {"protocol_version": 1, "revision": 1, "state": "pending"}
        if existing_thread:
            thread_store.create.assert_not_awaited()
        else:
            thread_metadata = thread_store.create.call_args.kwargs["metadata"]
            assert "ndt_delivery" not in thread_metadata and thread_metadata["label"] == "kept"
    asyncio.run(run())


@pytest.mark.parametrize(("status", "invalid_protocol"), [
    (RunStatus.success, False), (RunStatus.interrupted, False), (RunStatus.timeout, False),
    (RunStatus.error, True), (RunStatus.waiting_approval, True),
])
def test_stale_waiting_snapshot_does_not_reopen_a_terminal_or_unknown_protocol_run(tmp_path, monkeypatch, status, invalid_protocol):
    from test_ndt_phase_approvals import setup

    from app.gateway import approval_service, deps

    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            await control._persist("waiting_approval")
            manager = RunManager()
            record = await manager.create(store.thread_id, assistant_id="ndt", user_id=store.owner)
            manager._runs.pop(record.run_id)
            record.run_id, record.status = store.run_id, status
            if invalid_protocol:
                record.metadata["ndt_delivery"] = {"protocol_version": 2, "revision": 1, "state": "pending"}
            manager._runs[record.run_id] = record
            monkeypatch.setattr(approval_service, "get_session_factory", lambda: store.sf)
            monkeypatch.setattr(deps, "get_local_provider", lambda: SimpleNamespace(
                get_user=AsyncMock(return_value=SimpleNamespace(id=store.owner))))
            resume = AsyncMock()
            monkeypatch.setattr(approval_service, "resume_authorized", resume)
            app = SimpleNamespace(state=SimpleNamespace(run_manager=manager, run_event_store=object()))
            await approval_service.recover_decided_approvals(app)
            assert record.status == status
            resume.assert_not_awaited()
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_unreadable_saved_success_never_resumes_old_approval_and_later_recovers_only_marker(tmp_path, monkeypatch):
    from test_ndt_phase_approvals import setup

    from app.gateway import approval_service, deps
    from app.ndt.approvals import ApprovalMiddleware
    from deerflow.persistence.models.run_event import RunEventRow
    from deerflow.persistence.run.model import RunRow
    from deerflow.persistence.run.sql import RunRepository
    from deerflow.runtime.events.store.db import DbRunEventStore
    from deerflow.runtime.runs.delivery import read_delivery
    from deerflow.runtime.user_context import require_current_user

    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(lambda connection: RunRow.__table__.create(connection, checkfirst=True))
                await connection.run_sync(lambda connection: RunEventRow.__table__.create(connection, checkfirst=True))
            child = await control.child(key="reader", assignment="继续原任务", tools=[])
            proposal = await ApprovalMiddleware(control, child=child)._stage_proposal("phase_budget")
            await store.decide(proposal["approval_id"], revision=1, option_id="phase", idempotency_key="approved-before-crash")
            await control._persist("waiting_approval")
            repository, events = RunRepository(store.sf), DbRunEventStore(store.sf)
            await repository.put(store.run_id, thread_id=store.thread_id, assistant_id="ndt", user_id=store.owner,
                                 status="running", metadata={"ndt_delivery": {"protocol_version": 1, "revision": 1, "state": "pending"}})
            # Model/tool work has finished; simulate death after journal commit but before status publication.
            await events.commit_delivery(thread_id=store.thread_id, run_id=store.run_id, revision=1, user_id=store.owner,
                message={"id": "already-saved-final", "type": "ai", "content": "已经保存的完整答复"},
                status="success", reason="completed", business_outcome={"status": "completed", "goals": []})
            manager = RunManager(repository, delivery_protocol_version=1, event_store=events)
            original = await manager.get(store.run_id, user_id=store.owner)
            original_receipt = await read_delivery(original, events)
            app = SimpleNamespace(state=SimpleNamespace(run_manager=manager, run_event_store=events,
                                                       recovered_runs=[original]))
            monkeypatch.setattr(approval_service, "get_session_factory", lambda: store.sf)
            monkeypatch.setattr(deps, "get_local_provider", lambda: SimpleNamespace(
                get_user=AsyncMock(return_value=require_current_user())))
            resume, commit = AsyncMock(), AsyncMock(wraps=events.commit_delivery)
            monkeypatch.setattr(approval_service, "resume_authorized", resume)
            monkeypatch.setattr(events, "commit_delivery", commit)
            read_saved = events.get_delivery
            monkeypatch.setattr(events, "get_delivery", AsyncMock(side_effect=RuntimeError("temporary journal outage")))
            await approval_service.recover_decided_approvals(app)
            await approval_service.recover_orphaned_deliveries(app)
            unknown = await manager.get(store.run_id, user_id=store.owner)
            assert unknown.status == RunStatus.error
            assert unknown.metadata["ndt_delivery"]["state"] == "unknown"
            resume.assert_not_awaited()

            monkeypatch.setattr(events, "get_delivery", read_saved)
            await approval_service.recover_decided_approvals(app)
            await approval_service.recover_orphaned_deliveries(app)
            restored = await manager.get(store.run_id, user_id=store.owner)
            assert restored.status == RunStatus.success
            assert await read_delivery(restored, events) == original_receipt
            resume.assert_not_awaited()
            commit.assert_not_awaited()
            messages = await events.list_messages_by_run(store.thread_id, store.run_id, user_id=store.owner, limit=100)
            assert [row["content"]["id"] for row in messages] == ["already-saved-final"]
        finally:
            await engine.dispose()
    asyncio.run(run())
