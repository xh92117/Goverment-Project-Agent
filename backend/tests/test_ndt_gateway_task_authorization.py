"""Gateway task authority comes from authenticated identity and the actual request."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.gateway import approval_service, deps, internal_auth, services
from app.gateway.auth.models import User
from app.gateway.auth_middleware import AuthMiddleware
from app.gateway.routers import runs, thread_runs, threads
from app.ndt.approval_store import ApprovalConflict, ApprovalStore
from app.ndt.migrations import ensure_schema
from app.ndt.task_authorization import TASK_POLICY_RESERVED_KEYS, build_task_policy, request_reference
from deerflow.config.app_config import get_app_config
from deerflow.runtime import RunContext, RunManager, RunStatus
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge
from deerflow.runtime.user_context import reset_current_user, set_current_user


async def environment(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'policy.db'}")
    await ensure_schema(engine)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    user = User(email="policy@example.com", password_hash="test", token_version=3)
    provider = SimpleNamespace(get_user=AsyncMock(return_value=user))
    monkeypatch.setattr(deps, "get_local_provider", lambda: provider)
    monkeypatch.setattr(approval_service, "get_session_factory", lambda: sf)
    manager, bridge = RunManager(delivery_protocol_version=1), MemoryStreamBridge()
    thread_store = SimpleNamespace(get=AsyncMock(return_value=None), create=AsyncMock(),
                                   update_status=AsyncMock(), check_access=AsyncMock(return_value=True))
    cfg = get_app_config().model_copy(deep=True)
    cfg.subagents.approvals.enabled = False
    ctx = RunContext(checkpointer=None, thread_store=thread_store, app_config=cfg)
    monkeypatch.setattr(services, "get_run_context", lambda _: ctx)
    monkeypatch.setattr(services, "get_run_manager", lambda _: manager)
    monkeypatch.setattr(services, "get_stream_bridge", lambda _: bridge)
    monkeypatch.setattr(services, "validate_ndt_run", AsyncMock())
    monkeypatch.setattr(services, "resolve_agent_factory", lambda *args, **kwargs: object())
    calls = []

    async def worker(_bridge, _manager, record, **kwargs):
        control = kwargs["ctx"].execution_controller
        saved = await control.store.snapshot()
        assert saved["runtime"]["task_policy"] == control.state["task_policy"]
        calls.append((record, kwargs, saved))
        await manager.set_status(record.run_id, RunStatus.success)
        await bridge.publish_end(record.run_id)

    monkeypatch.setattr(services, "run_agent", worker)
    return SimpleNamespace(engine=engine, sf=sf, user=user, provider=provider, manager=manager,
                           bridge=bridge, ctx=ctx, calls=calls, thread_store=thread_store)


@pytest.mark.parametrize("preference", [None, True, False, "missing"])
def test_new_run_persists_actual_request_before_worker_and_ignores_forgery(tmp_path, monkeypatch, preference):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        token = set_current_user(env.user)
        forged = {key: {"forged": True} for key in TASK_POLICY_RESERVED_KEYS}
        config = {**forged, "metadata": dict(forged), "context": {**forged, "project_id": ""}, "configurable": dict(forged)}
        context = {**forged, "project_id": "", "ndt_mode": "general"}
        if preference != "missing":
            context["ndt_auto_approve_tools"] = preference
        body = thread_runs.RunCreateRequest(assistant_id="ndt", config=config, metadata={**forged, "label": "keep"},
            context=context, input={"messages": [{"role": "user", "id": "forged-id", "content": "计算这份输入，返回结果。"}]})
        original = body.model_dump()
        request = SimpleNamespace(state=SimpleNamespace(user=env.user, ndt_auth_kind="local"))
        try:
            record = await services.start_run(body, "thread", request)
            await record.task
            control = env.calls[0][1]["ctx"].execution_controller
            policy = control.state["task_policy"]
            actual = env.calls[0][1]["graph_input"]["messages"][0]
            assert policy["request_ref"] == request_reference(actual)
            assert policy["request_ref"]["message_id"] != "forged-id"
            assert approval_service._record_request_reference(record) == policy["request_ref"]
            assert policy["principal"] == {"kind": "local", "token_epoch": 3}
            assert record.metadata["ndt_task_policy"] == {"version": 1, "revision": 1}
            for container in (record.kwargs["config"], record.kwargs["config"]["metadata"],
                              record.kwargs["config"]["context"], record.kwargs["config"]["configurable"], control.config["context"]):
                assert not TASK_POLICY_RESERVED_KEYS.intersection(container)
            assert not TASK_POLICY_RESERVED_KEYS.intersection(env.thread_store.create.call_args.kwargs["metadata"])
            assert body.model_dump() == original
            assert len(env.calls) == 1
        finally:
            reset_current_user(token)
            await env.engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("path", ["/api/threads/thread/runs", "/api/threads/thread/runs/wait",
                                  "/api/threads/thread/runs/stream", "/api/runs/wait", "/api/runs/stream"])
def test_real_http_ingresses_preserve_auth_and_owner_checks(tmp_path, monkeypatch, path):
    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", "true")
    env = asyncio.run(environment(tmp_path, monkeypatch))
    monkeypatch.setattr(deps, "get_current_user_from_request", AsyncMock(return_value=env.user))
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(thread_runs.router)
    app.include_router(runs.router)
    app.state.run_manager, app.state.stream_bridge, app.state.thread_store = env.manager, env.bridge, env.thread_store
    app.state.run_event_store = MemoryRunEventStore()
    app.state.run_store = None
    try:
        with TestClient(app) as client:
            response = client.post(path, cookies={"access_token": "verified-by-resolver"}, json={
                "assistant_id": "ndt", "context": {"project_id": "", "ndt_mode": "general"},
                "input": {"messages": [{"role": "user", "content": "计算已提供的数据"}]}})
            assert response.status_code == 200, response.text
            async def settle():
                await asyncio.gather(*(record.task for record in env.manager._runs.values() if record.task is not None))
            client.portal.call(settle)
        assert len(env.calls) == 1
        record, _, saved = env.calls[0]
        assert record.user_id == str(env.user.id)
        assert saved["runtime"]["task_policy"]["scope"]["owner"] == str(env.user.id)
        assert env.thread_store.check_access.await_count == int(path.startswith("/api/threads/"))
    finally:
        asyncio.run(env.engine.dispose())


def case():
    message = HumanMessage(content="计算数据", id="actual-request")
    record = SimpleNamespace(user_id="owner", thread_id="thread", run_id="run", metadata={},
                             kwargs={"input": {"messages": [message.model_dump(mode="json")]}})
    store = SimpleNamespace(owner="owner", thread_id="thread", run_id="run", project_id="")
    policy = build_task_policy(owner="owner", thread_id="thread", run_id="run", project_id="",
                              request_message=message, principal={"kind": "local", "token_epoch": 3})
    return record, store, policy


@pytest.mark.parametrize("change", ["epoch", "missing", "unavailable"])
def test_current_principal_is_reloaded_and_revocation_fails_closed(monkeypatch, change):
    record, store, policy = case()
    reader = AsyncMock(return_value=SimpleNamespace(id="owner", token_version=3, system_role="user"))
    monkeypatch.setattr(deps, "get_local_provider", lambda: SimpleNamespace(get_user=reader))
    check = approval_service.principal_check_for(record, store)
    async def run():
        assert (await check(policy)).system_role == "user"
        if change == "epoch":
            reader.return_value.token_version = 4
        elif change == "missing":
            reader.return_value = None
        else:
            reader.side_effect = RuntimeError("private database failure")
        with pytest.raises(PermissionError, match="暂不可验证") as failure:
            await check(policy)
        assert "private database" not in str(failure.value)
        assert reader.await_count == 2
    asyncio.run(run())


@pytest.mark.parametrize("change", ["version", "null", "message", "scope", "missing"])
def test_saved_policy_cannot_downgrade_or_rebind(change):
    record, store, policy = case()
    runtime = {"task_policy": policy}
    if change == "version":
        policy["version"] = 99
    elif change == "null":
        runtime["task_policy"] = None
    elif change == "message":
        record.kwargs["input"]["messages"][0]["content"] = "另一个请求"
    elif change == "scope":
        policy["scope"]["owner"] = "another-owner"
    else:
        runtime = {}
        record.metadata["ndt_task_policy"] = {"version": 1, "revision": 1}
    with pytest.raises(ApprovalConflict):
        approval_service._saved_task_policy(record, store, runtime)


def test_legacy_config_does_not_issue_policy_and_metadata_hides_grants():
    record, store, policy = case()
    assert approval_service._saved_task_policy(record, store, {}) is None
    assert services.clean_task_policy_controls({"context": {"task_policy": policy, "project_id": "p"}}) == {"context": {"project_id": "p"}}
    for model in (threads.ThreadCreateRequest, threads.ThreadPatchRequest):
        assert model(metadata={"task_policy": policy, "ndt_task_policy": {"version": 1}, "label": "kept"}).metadata == {"label": "kept"}


def test_internal_epoch_uses_actual_credential_and_existing_allowlist(monkeypatch):
    monkeypatch.setattr(internal_auth, "_INTERNAL_AUTH_TOKEN", "deployment-a")
    record, store, policy = case()
    store.owner = record.user_id = "default"
    policy["scope"]["owner"] = "default"
    policy["principal"] = {"kind": "internal_channels", "caller": "channels", "ingress": "wait",
                           "token_epoch": internal_auth.internal_credential_epoch()}
    provider = AsyncMock()
    monkeypatch.setattr(deps, "get_local_provider", provider)
    async def run():
        check = approval_service.principal_check_for(record, store)
        assert (await check(policy)).id == "default"
        provider.assert_not_called()
        monkeypatch.setattr(internal_auth, "_INTERNAL_AUTH_TOKEN", "deployment-b")
        with pytest.raises(PermissionError):
            await check(policy)
        assert internal_auth.get_internal_permissions("POST", "/api/runs/wait", b"/api/runs/wait") is None
    asyncio.run(run())


@pytest.mark.parametrize("ingress", ["wait", "stream"])
def test_internal_http_run_persists_service_principal_without_local_user(tmp_path, monkeypatch, ingress):
    env = asyncio.run(environment(tmp_path, monkeypatch))
    monkeypatch.setattr(internal_auth, "_INTERNAL_AUTH_TOKEN", "test-service-credential")
    app = FastAPI()
    app.add_middleware(AuthMiddleware, enforce_local_auth=False)
    app.include_router(thread_runs.router)
    app.state.run_manager, app.state.stream_bridge, app.state.thread_store = env.manager, env.bridge, env.thread_store
    app.state.run_event_store = MemoryRunEventStore()
    try:
        with TestClient(app) as client:
            response = client.post(f"/api/threads/thread/runs/{ingress}", headers=internal_auth.create_internal_auth_headers(), json={
                "assistant_id": "ndt", "context": {"project_id": "", "ndt_mode": "general", "user_id": "forged-owner"},
                "input": {"messages": [{"role": "human", "content": "分析输入"}]}})
            assert response.status_code == 200, response.text
        record, _, saved = env.calls[0]
        policy = saved["runtime"]["task_policy"]
        assert record.user_id == "default" and policy["scope"]["owner"] == "default"
        assert policy["principal"] == {"kind": "internal_channels", "caller": "channels", "ingress": ingress,
                                       "token_epoch": internal_auth.internal_credential_epoch()}
        env.provider.get_user.assert_not_awaited()
    finally:
        asyncio.run(env.engine.dispose())


def test_persisted_stop_does_not_require_current_execution_identity(tmp_path, monkeypatch):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        token = set_current_user(env.user)
        try:
            record = await env.manager.create("thread", assistant_id="ndt", user_id=str(env.user.id))
            store = ApprovalStore(env.sf, owner=str(env.user.id), thread_id="thread", project_id="", run_id=record.run_id)
            await store.save(config={}, runtime={"stopped": False}, state="waiting_approval")
            record.status = RunStatus.waiting_approval
            record.task = asyncio.create_task(asyncio.Event().wait())
            monkeypatch.setattr(store, "list", AsyncMock(return_value=[{"state": "decided", "decision": {"option_id": "stop"}}]))
            monkeypatch.setattr(approval_service, "get_run_context", lambda _: env.ctx)
            monkeypatch.setattr(approval_service, "get_run_manager", lambda _: env.manager)
            monkeypatch.setattr(approval_service, "get_stream_bridge", lambda _: env.bridge)
            env.provider.get_user.side_effect = RuntimeError("identity storage unavailable")
            result = await asyncio.wait_for(approval_service.resume_authorized(record, object(), store), timeout=1)
            assert result["status"] == "interrupted" and record.abort_event.is_set()
            assert (await store.snapshot())["runtime"]["stopped"] is True
            assert not env.calls
            env.provider.get_user.assert_not_awaited()
        finally:
            reset_current_user(token)
            await env.engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("changed", [False, True])
def test_startup_internal_policy_reuses_saved_epoch_without_local_user(tmp_path, monkeypatch, changed):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        monkeypatch.setattr(internal_auth, "_INTERNAL_AUTH_TOKEN", "before-restart")
        manager = RunManager()
        message = HumanMessage(content="分析选中的数据", id="saved-human")
        record = await manager.create("thread", assistant_id="ndt", user_id="default",
            metadata={"ndt_task_policy": {"version": 1, "revision": 1}},
            kwargs={"input": {"messages": [message.model_dump(mode="json")]}})
        record.status = RunStatus.error  # Startup's orphan marker, without a final delivery proof.
        principal = {"kind": "internal_channels", "token_epoch": internal_auth.internal_credential_epoch(),
                     "caller": "channels", "ingress": "wait"}
        policy = build_task_policy(owner="default", thread_id="thread", project_id="", run_id=record.run_id,
                                   request_message=message, principal=principal)
        store = ApprovalStore(env.sf, owner="default", thread_id="thread", project_id="", run_id=record.run_id)
        await store.save(config={"context": {"principal": {"kind": "local"}}},
                         runtime={"task_policy": policy}, state="waiting_approval")
        monkeypatch.setattr(ApprovalStore, "list", AsyncMock(return_value=[{"state": "decided", "decision": {"option_id": "phase"}}]))
        resume = AsyncMock()
        monkeypatch.setattr(approval_service, "resume_authorized", resume)
        app = FastAPI()
        app.state.run_manager = manager
        if changed:
            monkeypatch.setattr(internal_auth, "_INTERNAL_AUTH_TOKEN", "after-restart")
        try:
            await approval_service.recover_decided_approvals(app)
            assert resume.await_count == int(not changed)
            assert record.status == (RunStatus.error if changed else RunStatus.waiting_approval)
            env.provider.get_user.assert_not_awaited()
            assert (await store.snapshot())["runtime"]["task_policy"]["principal"] == principal
        finally:
            await env.engine.dispose()
    asyncio.run(run())
