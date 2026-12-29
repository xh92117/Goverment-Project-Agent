"""Gateway contract authority and restoration use real scoped SQLite snapshots."""

import asyncio
import copy
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_ndt_gateway_task_authorization import environment

from app.gateway import approval_service, deps, services
from app.gateway.auth_middleware import AuthMiddleware
from app.gateway.routers import thread_runs, threads
from app.ndt import conversation_files
from app.ndt.approval_store import ApprovalConflict, ApprovalStore
from app.ndt.json_utils import canonical_json_hash
from app.ndt.task_authorization import request_reference
from deerflow.config.paths import Paths
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.user_context import reset_current_user, set_current_user

RESERVED = {"task_contract", "ndt_task_contract", "result_refs", "coordination_contract"}


def request_for(env):
    return SimpleNamespace(state=SimpleNamespace(user=env.user, ndt_auth_kind="local"))


def body_for(*, files=(), **kwargs):
    context = {"project_id": "", "ndt_mode": "general", **kwargs.pop("context", {})}
    return thread_runs.RunCreateRequest(assistant_id="ndt", input={"messages": [{"role": "user", "content": "使用提供的材料完成任务。",
        "additional_kwargs": {"files": list(files)}}]}, context=context, **kwargs)


@pytest.mark.parametrize("existing_thread", [False, True])
def test_new_contract_is_server_issued_before_worker_and_cannot_come_from_config_or_thread(tmp_path, monkeypatch, existing_thread):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        token = set_current_user(env.user)
        forged = {key: {"version": 99, "forged": True} for key in RESERVED}
        if existing_thread:
            env.thread_store.get.return_value = {"assistant_id": "ndt", "metadata": copy.deepcopy(forged)}
        body = body_for(metadata={**forged, "label": "keep"},
            config={**forged, "metadata": dict(forged), "configurable": dict(forged), "context": dict(forged)},
            context={**forged, "project_id": "", "ndt_mode": "general"})
        unchanged = body.model_dump()
        try:
            record = await services.start_run(body, "thread", request_for(env))
            await record.task
            actual_record, kwargs, saved = env.calls[0]
            contract = saved["runtime"]["task_contract"]
            assert contract["version"] == 1 and contract["revision"] == 1 and contract["state"] == "pending_intake"
            assert contract["origin_request_ref"] == request_reference(kwargs["graph_input"]["messages"][0])
            assert contract["scope"] == {"owner": str(env.user.id), "thread_id": "thread", "project_id": "", "run_id": record.run_id}
            assert contract["inputs"] == {} and contract["goals"] == []
            assert actual_record.metadata["ndt_task_contract"] == {"version": 1}
            assert not (RESERVED - {"ndt_task_contract"}).intersection(actual_record.metadata)
            for container in (kwargs["config"], kwargs["config"]["context"], kwargs["config"]["metadata"],
                              kwargs["config"]["configurable"], actual_record.kwargs["config"]):
                assert not RESERVED.intersection(container)
            assert "result_refs" not in saved["runtime"] and "coordination_contract" not in saved["runtime"]
            assert body.model_dump() == unchanged
            if not existing_thread:
                assert not RESERVED.intersection(env.thread_store.create.call_args.kwargs["metadata"])
            for schema in (threads.ThreadCreateRequest, threads.ThreadPatchRequest):
                assert schema(metadata={**forged, "label": "keep"}).metadata == {"label": "keep"}
        finally:
            reset_current_user(token)
            await env.engine.dispose()
    asyncio.run(run())


def test_real_http_run_exposes_only_server_contract_marker(tmp_path, monkeypatch):
    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", "true")
    env = asyncio.run(environment(tmp_path, monkeypatch))
    monkeypatch.setattr(deps, "get_current_user_from_request", AsyncMock(return_value=env.user))
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(thread_runs.router)
    app.state.run_manager, app.state.stream_bridge, app.state.thread_store = env.manager, env.bridge, env.thread_store
    app.state.run_event_store, app.state.run_store = MemoryRunEventStore(), None
    try:
        with TestClient(app) as client:
            body = body_for(metadata={key: {"version": 99} for key in RESERVED}, context={"ndt_mode": "general", "project_id": ""})
            response = client.post("/api/threads/thread/runs", cookies={"access_token": "verified-by-resolver"}, json=body.model_dump())
            assert response.status_code == 200, response.text
            assert response.json()["metadata"]["ndt_task_contract"] == {"version": 1}
            assert not (RESERVED - {"ndt_task_contract"}).intersection(response.json()["metadata"])
            async def settled():
                await asyncio.gather(*(record.task for record in env.manager._runs.values()))
            client.portal.call(settled)
        assert env.calls[0][2]["runtime"]["task_contract"]["scope"]["owner"] == str(env.user.id)
    finally:
        asyncio.run(env.engine.dispose())


@pytest.mark.parametrize("damage", ["missing_contract", "null_contract", "future_contract", "future_marker",
                                    "missing_marker", "null_marker_missing_contract", "bool_marker", "request_ref", "request_input", "owner"])
def test_restore_rejects_unknown_or_incomplete_contract_without_downgrade(tmp_path, monkeypatch, damage):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        token = set_current_user(env.user)
        try:
            record = await services.start_run(body_for(), "thread", request_for(env))
            await record.task
            saved = copy.deepcopy(env.calls[0][2])
            runtime = saved["runtime"]
            if damage in {"missing_contract", "null_marker_missing_contract"}:
                runtime.pop("task_contract")
                if damage.startswith("null_marker"):
                    record.metadata["ndt_task_contract"] = None
            elif damage == "null_contract":
                runtime["task_contract"] = None
            elif damage == "future_marker":
                record.metadata["ndt_task_contract"] = {"version": 99}
            elif damage == "missing_marker":
                record.metadata.pop("ndt_task_contract")
            elif damage == "bool_marker":
                record.metadata["ndt_task_contract"] = {"version": True}
            elif damage == "request_input":
                record.kwargs["input"]["messages"][0]["content"] = "另一个原始请求"
            else:
                contract = runtime["task_contract"]
                if damage == "future_contract":
                    contract["version"] = 99
                elif damage == "request_ref":
                    contract["origin_request_ref"]["message_id"] = "another-request"
                else:
                    contract["scope"]["owner"] = "another-owner"
                contract["content_hash"] = canonical_json_hash({key: value for key, value in contract.items() if key != "content_hash"})
            store = ApprovalStore(env.sf, owner=str(env.user.id), thread_id="thread", project_id="", run_id=record.run_id)
            await store.save(config=saved["config"], runtime=runtime, state="waiting_approval")
            restored = await ApprovalStore(env.sf, owner=store.owner, thread_id=store.thread_id, project_id="", run_id=record.run_id).snapshot()
            with pytest.raises(ApprovalConflict):
                await approval_service._restore_controller(record, store, restored["config"], env.ctx, restored["runtime"])
            assert len(env.calls) == 1
        finally:
            reset_current_user(token)
            await env.engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("task_policy", [False, True])
def test_legacy_without_contract_marker_keeps_existing_restore_semantics(tmp_path, monkeypatch, task_policy):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        token = set_current_user(env.user)
        try:
            record = await services.start_run(body_for(), "thread", request_for(env))
            await record.task
            saved = copy.deepcopy(env.calls[0][2])
            saved["runtime"].pop("task_contract")
            record.metadata.pop("ndt_task_contract")
            if not task_policy:
                saved["runtime"].pop("task_policy")
                saved["runtime"].pop("research")
                record.metadata.pop("ndt_task_policy")
            store = ApprovalStore(env.sf, owner=str(env.user.id), thread_id="thread", project_id="", run_id=record.run_id)
            await store.save(config=saved["config"], runtime=saved["runtime"], state="waiting_approval")
            saved = await store.snapshot()
            controller = await approval_service._restore_controller(record, store, saved["config"], env.ctx, saved["runtime"])
            assert controller.task_contract is None and (controller.task_policy is not None) == task_policy
            assert len(env.calls) == 1
        finally:
            reset_current_user(token)
            await env.engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("own_file", [True, False])
def test_gateway_upload_catalog_uses_authenticated_owner_bytes_not_client_path_or_hash(tmp_path, monkeypatch, own_file):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        paths = Paths(str(tmp_path / "scoped-files"))
        monkeypatch.setattr(conversation_files, "get_paths", lambda: paths)
        foreign = paths.sandbox_uploads_dir("thread", user_id="foreign-owner") / "source.txt"
        foreign.parent.mkdir(parents=True)
        foreign.write_bytes(b"FOREIGN BODY")
        if own_file:
            own = paths.sandbox_uploads_dir("thread", user_id=str(env.user.id)) / foreign.name
            own.parent.mkdir(parents=True)
            own.write_bytes(b"OWN BODY")
        token = set_current_user(env.user)
        try:
            body = body_for(files=[{"filename": foreign.name, "path": str(foreign), "owner": "foreign-owner",
                "content_hash": hashlib.sha256(foreign.read_bytes()).hexdigest()}], context={"user_id": "foreign-owner"})
            record = await services.start_run(body, "thread", request_for(env))
            await record.task
            contract = env.calls[0][2]["runtime"]["task_contract"]
            if own_file:
                source = next(iter(contract["inputs"].values()))
                assert source["content_hash"] == hashlib.sha256(b"OWN BODY").hexdigest()
                assert source["owner"] == str(env.user.id) and "text" not in source and "path" not in source
                assert contract["input_gaps"] == []
            else:
                assert contract["inputs"] == {}
                assert contract["input_gaps"] == [{"filename": foreign.name, "reason": "missing"}]
        finally:
            reset_current_user(token)
            await env.engine.dispose()
    asyncio.run(run())
