"""Task grants originate at ingress and survive restart without gaining authority."""

import asyncio
import copy
import importlib
import json
import sys

from app.ndt import worker_runner
import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from test_ndt_phase_approvals import setup
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.approval_store import ApprovalConflict
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime
from app.ndt.task_authorization import build_task_policy, public_task_policy, request_reference, validate_task_policy
from deerflow.runtime.user_context import require_current_user


def policy_for(store):
    return build_task_policy(owner=store.owner, thread_id=store.thread_id, project_id=store.project_id,
        run_id=store.run_id, request_message=HumanMessage(id="server-message", content="完成当前资料的摘要"),
        principal={"kind": "local", "token_epoch": 0})


@pytest.mark.parametrize("change", [
    lambda p: p.update(version=True), lambda p: p.update(version=2),
    lambda p: p.update(revision=True), lambda p: p.update(preview_only=1),
    lambda p: p["scope"].update(run_id="other"), lambda p: p["scope"].update(owner="other"),
    lambda p: p["principal"].update(token_epoch=True), lambda p: p["effects"].append("publish"),
    lambda p: p.update(client_approved=True), lambda p: p.update(request_ref={}),
])
def test_task_scope_rejects_mutated_authority(change):
    scope = dict(owner="owner", thread_id="thread", project_id="project", run_id="run")
    policy = build_task_policy(**scope, request_message=HumanMessage(id="server-id", content="Read"),
                              principal={"kind": "local", "token_epoch": 0})
    change(policy)
    with pytest.raises(ApprovalConflict):
        validate_task_policy(policy, **scope)


def test_task_request_binding_includes_content_and_files():
    message = HumanMessage(id="server-id", content="Read", additional_kwargs={"files": [{"id": "a"}]})
    ref = request_reference(message)
    assert request_reference(message.model_copy(deep=True)) == ref
    assert request_reference(message.model_copy(update={"content": "Write"})) != ref
    assert request_reference(message.model_copy(update={"additional_kwargs": {"files": [{"id": "b"}]}})) != ref


def test_task_scope_round_trip_revalidates_identity_and_budget(tmp_path):
    async def run():
        engine, store, old = await setup(tmp_path)
        calls, allowed = [], [True]

        async def principal_check(policy):
            calls.append(copy.deepcopy(policy))
            if not allowed[0]:
                raise PermissionError("Account revoked")
            return require_current_user()

        policy = policy_for(store)
        control = ApprovalRuntime(store, config=old.config, app_config=old.app_config,
                                  task_policy=policy, principal_check=principal_check)
        await control.initialize()
        saved = await store.snapshot()
        assert saved["runtime"]["task_policy"] == policy
        assert saved["runtime"]["research"]["budget_policy_version"] == 1
        assert public_task_policy(policy) == {"version": 1, "revision": 1}
        resumed = ApprovalRuntime(store, config=old.config, app_config=old.app_config,
                                  saved=saved["runtime"], principal_check=principal_check)
        await resumed.initialize()
        assert len(calls) == 2 and calls[0] == calls[1] == policy
        allowed[0] = False
        with pytest.raises(PermissionError, match="revoked"):
            await resumed.execution_identity()
        with pytest.raises(ApprovalConflict):
            ApprovalRuntime(store, config=old.config, app_config=old.app_config,
                saved={**saved["runtime"], "task_policy": None}, principal_check=principal_check)
        with pytest.raises(ApprovalConflict):
            ApprovalRuntime(store, config=old.config, app_config=old.app_config,
                saved={**saved["runtime"], "research": {}}, principal_check=principal_check)
        with pytest.raises(ApprovalConflict):
            ApprovalRuntime(store, config=old.config, app_config=old.app_config,
                saved=saved["runtime"], task_policy=policy, principal_check=principal_check)
        await engine.dispose()
    asyncio.run(run())


def test_client_config_never_creates_task_authority(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        forged = policy_for(store)
        config = {"context": {"task_policy": forged}, "configurable": {"task_policy": forged}}
        legacy = ApprovalRuntime(store, config=config, app_config=control.app_config)
        await legacy.initialize()
        assert legacy.task_policy is None and legacy.research is None
        saved = await store.snapshot()
        assert "task_policy" not in saved["runtime"]
        await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("automatic", [None, True])
@pytest.mark.parametrize("total_tools", [2, 10])
def test_authorized_worker_finishes_multiple_stages_without_human_budget_decisions(tmp_path, automatic, total_tools):
    async def run():
        engine, store, old = await setup(tmp_path)
        cfg = old.app_config
        cfg.subagents.approvals.max_tool_calls_per_phase = 1
        cfg.subagents.research.max_tool_calls = total_tools
        config = copy.deepcopy(old.config)
        if automatic is not None:
            config["context"]["ndt_auto_approve_tools"] = automatic

        async def principal_check(policy):
            return require_current_user()

        control = ApprovalRuntime(store, config=config, app_config=cfg,
            task_policy=policy_for(store), principal_check=principal_check)
        await control.initialize()
        control.research.resume_clock()
        effects = []

        async def read_part(part: int):
            """Read one assigned part."""
            effects.append(part)
            return {"status": "succeeded", "part": part, "value": part * 10}

        tool = StructuredTool.from_function(coroutine=read_part, name="web_fetch")
        child = await control.child(key="reader", assignment="读取三个部分", tools=[tool.name])
        messages = [AIMessage(content="", tool_calls=[{"name": tool.name, "args": {"part": i}, "id": f"part-{i}"}])
                    for i in range(1, 4)] + [AIMessage(content="已读取部分已交回。")]
        graph = create_agent(model=CaptureModel(responses=messages), tools=[tool],
                             middleware=[ApprovalMiddleware(control, child=child)])
        result = await graph.ainvoke({"messages": [HumanMessage(content="读取三个部分")]},
                                    {"configurable": child.checkpoint_config()})
        assert not result.get("__interrupt__")
        assert await store.list() == []
        assert effects == ([1, 2] if total_tools == 2 else [1, 2, 3])
        successful = [json.loads(m.content) for m in result["messages"] if isinstance(m, ToolMessage) and m.status != "error"]
        assert [item["value"] for item in successful] == [i * 10 for i in effects]
        assert len(control.research.tool_attempts) == len(effects)
        assert child.info.get("applied_task_stages")
        assert not child.info.get("applied_stage_approvals")
        persisted = (await store.snapshot())["runtime"]
        assert len(persisted["research"]["tool_attempts"]) == len(effects)
        await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("tool_limit", [10, 3])
def test_two_real_workers_create_read_and_revise_one_scoped_file_without_approval(tmp_path, ndt, monkeypatch, tool_limit):
    from test_lead_agent_model_resolution import _make_app_config, _make_model

    from app.ndt import agent, conversation_files, experts
    from deerflow.config.paths import Paths

    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    executor = importlib.import_module("deerflow.subagents.executor")
    for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
        monkeypatch.setattr(worker_runner, name, getattr(executor, name))
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(conversation_files, "get_paths", lambda: paths)
    active_model = []
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: active_model[0])

    def model_for(calls):
        return CaptureModel(responses=[*[AIMessage(content="", tool_calls=[call]) for call in calls],
            AIMessage(content="", tool_calls=[{"name": "stage_progress", "id": "handoff", "args": {
                "outcome": "complete", "summary": "已保存所要求的正文。", "remaining": []}}]),
            AIMessage(content="已交付。")])

    async def run():
        engine, store, old = await setup(tmp_path)
        cfg = _make_app_config([_make_model("test", supports_thinking=False)])
        cfg.checkpointer = old.app_config.checkpointer
        cfg.subagents.research.max_tool_calls = tool_limit

        async def principal_check(policy):
            return require_current_user()

        control = ApprovalRuntime(store, config=old.config, app_config=cfg,
            task_policy=policy_for(store), principal_check=principal_check)
        await control.initialize()
        control.research.resume_clock()
        delegate = experts.make_delegate(None, prompts={}, app_config=cfg, model_name="test",
            middleware=agent.NdtScopeMiddleware, owner=store.owner, thread_id=store.thread_id,
            approval_runtime=control, research_run=control.research)
        active_model[:] = [model_for([{"name": "write_conversation_file", "id": "create", "args": {
            "filename": "answer.txt", "content": "First version"}}])]
        first = await delegate("temporary", "创建所需正文文件", role="起草", tool_names=("write_conversation_file",))
        assert first["execution_status"] == "completed" and first["stage_outcome"] == "complete", first
        output = first["delegation_receipt"]["conversation_outputs"][0]
        active_model[:] = [model_for([
            {"name": "read_conversation_file", "id": "read", "args": {"output_ref": output["output_ref"], "expected_hash": output["content_hash"]}},
            {"name": "write_conversation_file", "id": "revise", "args": {"filename": output["filename"], "content": "Revised version",
                "output_ref": output["output_ref"], "expected_hash": output["content_hash"]}},
        ])]
        second = await delegate("temporary", "读取并修订所需正文", role="修订", tool_names=("read_conversation_file", "write_conversation_file"),
                                output_refs=[output["output_ref"]])
        assert second["execution_status"] == "completed" and second["stage_outcome"] == "complete", second
        revised = second["delegation_receipt"]["conversation_outputs"][0]
        assert revised["output_ref"] == output["output_ref"] and revised["content_hash"] != output["content_hash"]
        saved_files = list(paths.sandbox_outputs_dir(store.thread_id, user_id=store.owner).glob("*-answer.txt"))
        assert len(saved_files) == 1 and saved_files[0].read_text(encoding="utf-8") == "Revised version"
        assert await store.list() == []
        with pytest.raises(PermissionError):
            await delegate("temporary", "读取未知成果", role="读取", tool_names=("read_conversation_file",), output_refs=["0" * 64])
        assert len(control.state["children"]) == 2
        assert all(item["status"] == "task_authorized" for child in control.state["children"].values()
                   for item in child.get("write_authorizations", {}).values())
        await engine.dispose()
    asyncio.run(run())
