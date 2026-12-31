"""Server-only bundle selection at real Gateway ingresses and durable restore."""

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from pydantic import ValidationError
from test_ndt_gateway_task_authorization import environment
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.gateway import approval_service, deps, internal_auth, services
from app.gateway.auth_middleware import AuthMiddleware
from app.gateway.routers import runs, thread_runs, threads
from app.ndt.approval_store import ApprovalConflict, ApprovalStore
from app.ndt.approvals import digest, policy_digest
from app.ndt.roles import EXPERT_SKILLS
from app.ndt.tool_protocol import action_call, action_of
from deerflow.config.app_config import AppConfig
from deerflow.persistence.models.run_event import RunEventRow
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.run.sql import RunRepository
from deerflow.runtime import RunManager, RunStatus
from deerflow.runtime.events.store.db import DbRunEventStore
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.user_context import reset_current_user, set_current_user
from deerflow.tools.ndt_protocol import EXPERT_TOOLS, LEAD_TOOLS

BUNDLES = ("authorization-v1", "coordination-v1")
KEY = "ndt_new_run_bundle"
INGRESSES = [
    ("local", "/api/threads/thread/runs"),
    ("local", "/api/threads/thread/runs/wait"),
    ("local", "/api/threads/thread/runs/stream"),
    ("local", "/api/runs/wait"),
    ("local", "/api/runs/stream"),
    ("internal", "/api/threads/thread/runs/wait"),
    ("internal", "/api/threads/thread/runs/stream"),
]


def test_model_visible_commands_have_no_internal_envelope(ndt):
    expert = {tool.name: tool for role in EXPERT_SKILLS for tool in ndt.expert_tools(role) if tool.name in EXPERT_TOOLS}
    lead = {tool.name: tool for tool in ndt.lead_tools()}
    assert expert.keys() == EXPERT_TOOLS.keys() and len(expert) == 27
    assert lead.keys() == LEAD_TOOLS.keys() and len(lead) == 5
    for tool in (*expert.values(), *lead.values()):
        properties = tool.tool_call_schema.model_json_schema()["properties"]
        assert not {"operation", "action", "request", "runtime"}.intersection(properties), tool.name


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["calculate_demo", "check_demo_input"])
async def test_demo_wire_round_trips_to_internal_request(ndt, monkeypatch, name):
    tool = next(t for t in ndt.expert_tools("ndt-data-analyst") if t.name == name)
    args = {"dataset_id": "sample", "dataset_version": 1, "raw_sha256": "a" * 64, "input_format": "pile-round-trip-csv-v1"}
    if name == "calculate_demo":
        args["source_plan_version_id"] = "version"
    action = {"operation": EXPERT_TOOLS[name], "request": args}
    call = action_call(action, "demo")
    assert call == {"name": name, "id": "demo", "args": args}
    assert action_of(call) == action
    with pytest.raises(ValidationError):
        tool.args_schema.model_validate({"request": args})
    dispatch = AsyncMock(return_value={})
    monkeypatch.setattr(ndt, "dispatch", dispatch)
    assert (await tool.ainvoke(args))["state"] == "succeeded"
    assert dispatch.await_args.args[0].model_dump(mode="json") == action
    receipt, = await ndt.trace()
    assert receipt["references"]["action_arguments_sha256"] == digest(action)


@pytest.mark.asyncio
@pytest.mark.parametrize("action,public", [
    ({"operation": "delegate", "expert": "ndt-report-writer", "task": "save", "write_operations": ["draft_create", "draft_update"]},
     ["create_draft", "update_draft"]),
    ({"operation": "plan", "nodes": [
        {"node_id": "read", "worker": "ndt-data-analyst", "task": "check", "acceptance": "analysis_succeeded",
         "required_operations": ["result"]},
        {"node_id": "verify", "worker": "ndt-standards-expert", "task": "verify", "acceptance": "ndt_action_verified",
         "required_operations": ["project", "read_public_standard"]}]},
     [["get_analysis_result"], ["get_project", "read_public_standard"]]),
])
async def test_lead_operation_names_round_trip_into_durable_actions(ndt, monkeypatch, action, public):
    from app.ndt.tools import ActionInput

    original = copy.deepcopy(action)
    call = action_call(action, "lead")
    args = call["args"]
    actual = args.get("write_operations") or [node["required_operations"] for node in args["nodes"]]
    assert actual == public and action == original
    assert action_of(call) == original
    legacy = action_call(action, "lead", legacy=True)
    assert legacy["args"] == {"action": original} and action_of(legacy) == original
    tool = next(t for t in ndt.lead_tools() if t.name == call["name"])
    expected = ActionInput(action=original).action
    dispatch = AsyncMock(return_value={})
    monkeypatch.setattr(ndt, "dispatch", dispatch)
    assert (await tool.ainvoke(args))["state"] == "succeeded"
    assert dispatch.await_args.args[0] == expected
    receipt, = await ndt.trace()
    assert receipt["references"]["action_arguments_sha256"] == digest(expected.model_dump(mode="json"))
    if action["operation"] == "plan":
        plan = await ndt.plan_store.create(dispatch.await_args.args[0].nodes)
        assert (await ndt.plan_store.read(plan.plan_id)).nodes == expected.model_dump(mode="json")["nodes"]


@pytest.mark.parametrize("name,args", [
    ("delegate_expert", {"expert": "ndt-report-writer", "task": "save", "write_operations": ["create_draft", "draft_update"]}),
    ("create_plan", {"nodes": [{"node_id": "read", "worker": "ndt-data-analyst", "task": "verify",
                               "acceptance": "ndt_action_verified", "required_operations": ["get_project", "result"]}]}),
])
def test_lead_calls_reject_mixed_operation_names(ndt, name, args):
    assert action_of({"name": name, "args": args}) == {}
    with pytest.raises(ValidationError):
        next(t for t in ndt.lead_tools() if t.name == name).args_schema.model_validate(args)


def body_for(**kwargs):
    return thread_runs.RunCreateRequest(assistant_id=kwargs.pop("assistant_id", "ndt"),
        input={"messages": [{"role": "user", "content": "分析提供的内容；原文包含 ndt_new_run_bundle。"}]},
        context=kwargs.pop("context", {"project_id": "", "ndt_mode": "general"}), **kwargs)


def request_for(env):
    return SimpleNamespace(state=SimpleNamespace(user=env.user, ndt_auth_kind="local"))


def assert_bundle(record, saved, bundle):
    assert record.metadata["ndt_delivery"]["protocol_version"] == 1
    assert record.metadata["ndt_task_policy"] == {"version": 1, "revision": 1}
    assert saved["runtime"]["task_policy"]["version"] == 1
    if bundle == "coordination-v1":
        assert record.metadata["ndt_task_contract"] == {"version": 1}
        assert saved["runtime"]["task_contract"]["version"] == 1
    else:
        assert "ndt_task_contract" not in record.metadata
        assert "task_contract" not in saved["runtime"]


def test_default_and_bundle_flip_do_not_expire_existing_approval_policy(tmp_path, monkeypatch):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        try:
            assert env.ctx.app_config.ndt_new_run_bundle == "coordination-v1"
            before = policy_digest(env.ctx.app_config)
            env.ctx.app_config.ndt_new_run_bundle = "authorization-v1"
            assert policy_digest(env.ctx.app_config) == before
        finally:
            await env.engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("value", [None, False, "legacy", "future-v2"])
def test_unknown_server_bundle_is_rejected_by_configuration(value):
    with pytest.raises(ValidationError, match=KEY):
        AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, KEY: value})


@pytest.mark.parametrize("bundle", BUNDLES)
@pytest.mark.parametrize("auth_kind,path", INGRESSES)
def test_all_real_creation_routes_pin_one_server_bundle_before_worker(tmp_path, monkeypatch, bundle, auth_kind, path):
    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", "true")
    env = asyncio.run(environment(tmp_path, monkeypatch))
    env.ctx.app_config.ndt_new_run_bundle = bundle
    opposite = next(item for item in BUNDLES if item != bundle)
    forged = {KEY: opposite, "ndt_task_policy": {"version": 99}, "ndt_task_contract": {"version": 99}}
    env.thread_store.get.return_value = {"assistant_id": "ndt", "metadata": copy.deepcopy(forged)}
    monkeypatch.setattr(deps, "get_current_user_from_request", AsyncMock(return_value=env.user))
    monkeypatch.setattr(internal_auth, "_INTERNAL_AUTH_TOKEN", "isolated-test-service-token")
    app = FastAPI()
    app.add_middleware(AuthMiddleware, enforce_local_auth=auth_kind == "local")
    app.include_router(thread_runs.router)
    app.include_router(runs.router)
    app.state.run_manager, app.state.stream_bridge, app.state.thread_store = env.manager, env.bridge, env.thread_store
    app.state.run_event_store, app.state.run_store = MemoryRunEventStore(), None
    try:
        with TestClient(app) as client:
            body = body_for(metadata=copy.deepcopy(forged),
                config={**forged, "metadata": dict(forged), "context": dict(forged), "configurable": dict(forged)},
                context={**forged, "project_id": "", "ndt_mode": "general"})
            auth = ({"headers": internal_auth.create_internal_auth_headers()} if auth_kind == "internal"
                    else {"cookies": {"access_token": "verified-by-test-resolver"}})
            response = client.post(path, json=body.model_dump(), **auth)
            assert response.status_code == 200, response.text
            async def settled():
                await asyncio.gather(*(record.task for record in env.manager._runs.values()))
            client.portal.call(settled)
        assert len(env.calls) == 1
        record, kwargs, saved = env.calls[0]
        assert_bundle(record, saved, bundle)
        assert KEY not in record.metadata
        for container in (kwargs["config"], kwargs["config"]["context"], kwargs["config"]["metadata"],
                          kwargs["config"]["configurable"], record.kwargs["config"], saved["config"]):
            assert KEY not in container
        assert KEY in kwargs["graph_input"]["messages"][0].content
        expected_owner = "default" if auth_kind == "internal" else str(env.user.id)
        assert record.user_id == saved["runtime"]["task_policy"]["scope"]["owner"] == expected_owner
        for schema in (threads.ThreadCreateRequest, threads.ThreadPatchRequest):
            assert schema(metadata={KEY: opposite, "label": "kept"}).metadata == {"label": "kept"}
    finally:
        asyncio.run(env.engine.dispose())


@pytest.mark.parametrize("default", BUNDLES)
@pytest.mark.parametrize("history", ["legacy", "delivery", "authorization", "coordination"])
def test_restore_uses_saved_protocols_with_new_default_and_inherited_forgery(tmp_path, monkeypatch, default, history):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        token = set_current_user(env.user)
        try:
            record = await services.start_run(body_for(), "thread", request_for(env))
            await record.task
            saved = copy.deepcopy(env.calls[0][2])
            if history != "coordination":
                saved["runtime"].pop("task_contract")
                record.metadata.pop("ndt_task_contract")
            if history in {"legacy", "delivery"}:
                for field in ("task_policy", "research"):
                    saved["runtime"].pop(field, None)
                record.metadata.pop("ndt_task_policy")
            if history == "legacy":
                record.metadata.pop("ndt_delivery")
            env.ctx.app_config.ndt_new_run_bundle = default
            saved["config"].update({KEY: default, "task_policy": {"version": 99}, "task_contract": {"version": 99}})
            store = ApprovalStore(env.sf, owner=str(env.user.id), thread_id="thread", project_id="", run_id=record.run_id)
            await store.save(config=saved["config"], runtime=saved["runtime"], state="waiting_approval")
            # Reopen the durable snapshot; restore may not re-sign it or change revision.
            reopened = ApprovalStore(env.sf, owner=store.owner, thread_id="thread", project_id="", run_id=record.run_id)
            before = await reopened.snapshot()
            metadata_before = copy.deepcopy(record.metadata)
            controller = await approval_service._restore_controller(record, reopened, before["config"], env.ctx, before["runtime"])
            assert (controller.task_policy is not None) == (history in {"authorization", "coordination"})
            assert (controller.task_contract is not None) == (history == "coordination")
            if controller.task_policy:
                assert controller.task_policy == before["runtime"]["task_policy"]
            if controller.task_contract:
                assert controller.task_contract == before["runtime"]["task_contract"]
            assert record.metadata == metadata_before and await reopened.snapshot() == before
            assert KEY not in controller.config
            assert len(env.calls) == 1
        finally:
            reset_current_user(token)
            await env.engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("marker", [None, {"version": 99, "revision": 1}, {"version": True, "revision": 1},
    {"version": 1, "revision": True}, {"version": 1, "revision": 2}, {"version": 1, "revision": 1, "extra": True}])
def test_saved_policy_marker_must_match_real_snapshot_without_downgrade(tmp_path, monkeypatch, marker):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        token = set_current_user(env.user)
        try:
            record = await services.start_run(body_for(), "thread", request_for(env))
            await record.task
            saved = env.calls[0][2]
            record.metadata["ndt_task_policy"] = marker
            env.ctx.app_config.ndt_new_run_bundle = "authorization-v1"
            store = ApprovalStore(env.sf, owner=str(env.user.id), thread_id="thread", project_id="", run_id=record.run_id)
            with pytest.raises(ApprovalConflict, match="任务授权版本或绑定无效"):
                await approval_service._restore_controller(record, store, saved["config"], env.ctx, saved["runtime"])
            assert len(env.calls) == 1
        finally:
            reset_current_user(token)
            await env.engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True])
def test_bundle_flip_during_prepare_keeps_claim_and_stop_authority(tmp_path, monkeypatch, cancel):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        token = set_current_user(env.user)
        entered, release = asyncio.Event(), asyncio.Event()
        prepare = approval_service.prepare_controller
        async def delayed(record, config, ctx, **kwargs):
            entered.set()
            await release.wait()
            return await prepare(record, config, ctx, **kwargs)
        monkeypatch.setattr(approval_service, "prepare_controller", delayed)
        try:
            first = asyncio.create_task(services.start_run(body_for(), "first-thread", request_for(env)))
            await asyncio.wait_for(entered.wait(), timeout=2)
            record = next(iter(env.manager._runs.values()))
            assert record.metadata["ndt_task_contract"] == {"version": 1}
            env.ctx.app_config.ndt_new_run_bundle = "authorization-v1"
            if cancel:
                await env.manager.cancel(record.run_id)
            release.set()
            first_record = await asyncio.wait_for(first, timeout=2)
            if first_record.task:
                await first_record.task
            if cancel:
                assert first_record.status == RunStatus.interrupted and not env.calls
                assert first_record.abort_event.is_set()
            else:
                assert_bundle(first_record, env.calls[0][2], "coordination-v1")
            second = await services.start_run(body_for(), "second-thread", request_for(env))
            await second.task
            assert_bundle(second, env.calls[-1][2], "authorization-v1")
            assert len(env.calls) == (1 if cancel else 2)
        finally:
            release.set()
            reset_current_user(token)
            await env.engine.dispose()
    asyncio.run(run())


def test_ndt_alias_uses_same_selector_and_non_ndt_does_not(tmp_path, monkeypatch):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        env.ctx.app_config.ndt_new_run_bundle = "authorization-v1"
        token = set_current_user(env.user)
        selector = Mock(wraps=services._new_ndt_protocol_markers)
        monkeypatch.setattr(services, "_new_ndt_protocol_markers", selector)
        try:
            alias = await services.start_run(body_for(assistant_id="lead_agent",
                context={"agent_name": "ndt", "project_id": "", "ndt_mode": "general"}), "alias-thread", request_for(env))
            await alias.task
            assert alias.assistant_id == "ndt"
            assert_bundle(alias, env.calls[0][2], "authorization-v1")
            ordinary_calls = []
            async def ordinary_worker(bridge, manager, record, **kwargs):
                ordinary_calls.append(kwargs)
                await manager.set_status(record.run_id, RunStatus.success)
                await bridge.publish_end(record.run_id)
            monkeypatch.setattr(services, "run_agent", ordinary_worker)
            ordinary = await services.start_run(body_for(assistant_id="lead_agent", context={}), "ordinary-thread", request_for(env))
            await ordinary.task
            assert len(ordinary_calls) == 1 and ordinary_calls[0]["ctx"].execution_controller is None
            assert not {"ndt_task_policy", "ndt_task_contract", "ndt_delivery"}.intersection(ordinary.metadata)
            assert selector.call_count == 1
        finally:
            reset_current_user(token)
            await env.engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("bundle", BUNDLES)
def test_restarted_authorized_resume_keeps_saved_bundle_and_request(tmp_path, monkeypatch, bundle):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        env.ctx.app_config.ndt_new_run_bundle = bundle
        async with env.engine.begin() as connection:
            await connection.run_sync(RunRow.__table__.create)
            await connection.run_sync(RunEventRow.__table__.create)
        repository, events = RunRepository(env.sf), DbRunEventStore(env.sf)
        manager = RunManager(repository, delivery_protocol_version=1, event_store=events)
        monkeypatch.setattr(services, "get_run_manager", lambda _: manager)
        selector = Mock(wraps=services._new_ndt_protocol_markers)
        monkeypatch.setattr(services, "_new_ndt_protocol_markers", selector)
        seen = []
        async def waiting_worker(bridge, run_manager, record, **kwargs):
            control = kwargs["ctx"].execution_controller
            await control._persist("waiting_approval")
            seen.append(await control.store.snapshot())
            await run_manager.finalize_delivery(record, events, status=RunStatus.waiting_approval, reason="waiting_approval")
            await bridge.publish_end(record.run_id)
        monkeypatch.setattr(services, "run_agent", waiting_worker)
        token = set_current_user(env.user)
        try:
            record = await services.start_run(body_for(), "thread", request_for(env))
            await record.task
            assert record.status == RunStatus.waiting_approval
            assert record.metadata["ndt_delivery"]["state"] == "persisted"
            env.ctx.app_config.ndt_new_run_bundle = next(item for item in BUNDLES if item != bundle)
            restarted = RunManager(repository, delivery_protocol_version=1, event_store=events)
            reloaded = await restarted.get(record.run_id, user_id=str(env.user.id))
            assert reloaded.store_only and reloaded.task is None
            monkeypatch.setattr(approval_service, "get_run_manager", lambda _: restarted)
            monkeypatch.setattr(approval_service, "get_run_context", lambda _: env.ctx)
            monkeypatch.setattr(approval_service, "get_stream_bridge", lambda _: env.bridge)
            async def resumed_worker(bridge, run_manager, original, **kwargs):
                control = kwargs["ctx"].execution_controller
                assert control.task_policy == seen[0]["runtime"]["task_policy"]
                assert control.task_contract == seen[0]["runtime"].get("task_contract")
                seen.append(await control.store.snapshot())
                await run_manager.finalize_delivery(original, events, status=RunStatus.success,
                    message=AIMessage(content="Isolated continuation result."))
                await bridge.publish_end(original.run_id)
            monkeypatch.setattr(approval_service, "run_agent", resumed_worker)
            store = ApprovalStore(env.sf, owner=str(env.user.id), thread_id="thread", project_id="", run_id=record.run_id)
            result = await approval_service.resume_authorized(reloaded, request_for(env), store)
            assert result["status"] == "pending"
            await reloaded.task
            assert reloaded.status == RunStatus.success and reloaded.metadata["ndt_delivery"]["revision"] == 2
            assert_bundle(reloaded, seen[-1], bundle)
            assert len(seen) == 2 and selector.call_count == 1
            assert seen[1] == seen[0]  # Restoring authorization did not re-sign or rewrite the snapshot.
        finally:
            reset_current_user(token)
            await env.engine.dispose()
    asyncio.run(run())


def test_valid_historical_policy_without_public_summary_is_not_resigned(tmp_path, monkeypatch):
    async def run():
        env = await environment(tmp_path, monkeypatch)
        token = set_current_user(env.user)
        try:
            record = await services.start_run(body_for(), "thread", request_for(env))
            await record.task
            saved = env.calls[0][2]
            record.metadata.pop("ndt_task_policy")
            store = ApprovalStore(env.sf, owner=str(env.user.id), thread_id="thread", project_id="", run_id=record.run_id)
            restored = await approval_service._restore_controller(record, store, saved["config"], env.ctx, saved["runtime"])
            assert restored.task_policy == saved["runtime"]["task_policy"]
            assert "ndt_task_policy" not in record.metadata
        finally:
            reset_current_user(token)
            await env.engine.dispose()
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("name,public,internal,changed", [
    ("delegate_expert", "submit_analysis", "submit", "publish_result"),
    ("create_plan", "get_analysis_result", "result", "get_project"),
])
async def test_lead_receipt_keeps_internal_argument_hash(tmp_path, name, public, internal, changed):
    from langchain_core.messages import ToolMessage
    from test_ndt_phase_approvals import setup

    from app.ndt.approvals import ApprovalMiddleware
    from app.ndt.orchestrator.review import trusted_handoff

    def arguments(operation):
        if name == "delegate_expert":
            return {"expert": "ndt-data-analyst", "task": "提交分析", "write_operations": [operation]}
        return {"nodes": [{"node_id": "read", "worker": "ndt-data-analyst", "task": "核对分析结果",
                           "acceptance": "ndt_action_verified", "required_operations": [operation]}]}

    engine, store, control = await setup(tmp_path)
    try:
        middleware = ApprovalMiddleware(control)
        call = {"id": "dispatch", "name": name, "args": arguments(public)}
        handler = AsyncMock(return_value=ToolMessage(name=name, tool_call_id=call["id"], content='{"state":"succeeded"}'))
        request = SimpleNamespace(tool_call=call, runtime=None)
        message = await middleware.awrap_tool_call(request, handler)
        receipt = await store.receipt(digest([store.run_id, "lead", call["id"]]))
        assert receipt["arguments_hash"] == digest(arguments(internal))
        assert await trusted_handoff(control, call, message)
        assert await middleware.awrap_tool_call(request, handler) == message
        assert not await trusted_handoff(control, {**call, "args": arguments(internal)}, message)
        mismatch = {**call, "args": arguments(changed)}
        assert not await trusted_handoff(control, mismatch, message)
        with pytest.raises(ApprovalConflict):
            await middleware.awrap_tool_call(SimpleNamespace(tool_call=mismatch, runtime=None), handler)
        handler.assert_awaited_once()
    finally:
        await engine.dispose()
