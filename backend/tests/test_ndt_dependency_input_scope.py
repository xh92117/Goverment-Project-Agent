"""Reviewed dependency text carries provenance without granting raw-upload access."""

import asyncio
import hashlib
import importlib
import json
import sys
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_phase_approvals import approval_reviewer, setup
from test_ndt_review_20260917 import CaptureModel
from test_ndt_task_authorization import policy_for

from app.ndt import agent, conversation_files as files, experts, result_refs
from app.ndt.approvals import ApprovalRuntime, current_approval_runtime, plan_node_acceptance
from app.ndt.delivery_goals import UserGoal
from app.ndt.planning import DependencyReadProgress, PlanStore, execute_persisted_plan
from app.ndt.task_contract import build_task_contract
from app.ndt.tools import PlanInput, PlanNode
from deerflow.config.paths import Paths
from deerflow.runtime.user_context import require_current_user
from deerflow.sandbox.file_versions import FileVersionConflict


def call(name, call_id, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "id": call_id, "args": args}])


@pytest.mark.parametrize("case", ["derived", "restored", "direct_reader", "uncovered", "unread_dependency"])
def test_real_plan_worker_receives_only_its_direct_inputs(tmp_path, monkeypatch, case):
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)
    monkeypatch.setattr(result_refs, "get_paths", lambda: paths)
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    executor = importlib.import_module("deerflow.subagents.executor")
    for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
        monkeypatch.setattr(experts, name, getattr(executor, name))

    async def run():
        engine, store, old = await setup(tmp_path)
        cfg = _make_app_config([_make_model("test", supports_thinking=False)])
        policy = policy_for(store)
        uploads = paths.sandbox_uploads_dir(store.thread_id, user_id=store.owner)
        uploads.mkdir(parents=True)
        for filename, body in (("source.txt", "Input count: 17."), ("extra.txt", "Separate direct input.")):
            (uploads / filename).write_text(body, encoding="utf-8")
        sources = files.describe_conversation_inputs(owner=store.owner, thread_id=store.thread_id,
            request_ref=policy["request_ref"], files=[{"filename": name} for name in ("source.txt", "extra.txt")])
        source_ref, extra_ref = [item["input_ref"] for item in sources]

        async def principal_check(_):
            return require_current_user()

        control = ApprovalRuntime(store, config=old.config, app_config=cfg, task_policy=policy,
            task_contract=build_task_contract(policy, inputs=sources), principal_check=principal_check)
        control.lead_model = approval_reviewer()
        token = current_approval_runtime.set(control)
        try:
            await control.initialize()
            await control.bind_task_goals([
                UserGoal("g1", "Read the source", need="provided_material", output="answer", operation="read", input_refs=(source_ref,)),
                UserGoal("g2", "Use the reviewed result", need="provided_material", output="answer", operation="compute",
                    input_refs=(source_ref, extra_ref) if case == "uncovered" else (source_ref,), depends_on=("g1",)),
            ])
            control.research.resume_clock()
            body = "The checked input count is 17."
            sha = hashlib.sha256(body.encode()).hexdigest()
            responses = [call("read_conversation_file", "raw", input_ref=source_ref),
                call("stage_progress", "upstream-result", outcome="complete", summary="Read full source.", remaining=[], result_body=body),
                AIMessage(content=body)]
            if case != "unread_dependency":
                responses.append(call("read_dependency", "dependency", node_id="source", sha256=sha))
            responses += [call("stage_progress", "consumer-result", outcome="complete", summary="Used reviewed result.", remaining=[],
                result_body="The requested doubled count is 34.")]
            if case in {"direct_reader", "uncovered", "unread_dependency"}:
                responses.append(call("stage_progress", "consumer-blocked", outcome="blocked", summary="Required input unread.",
                    remaining=["Read the assigned input."]))
            responses.append(AIMessage(content="Finished."))
            model = CaptureModel(responses=responses)
            monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: model)
            delegate = experts.make_delegate(None, prompts={}, app_config=cfg, model_name="test", middleware=agent.NdtScopeMiddleware,
                owner=store.owner, thread_id=store.thread_id, approval_runtime=control, research_run=control.research)
            plans = PlanStore(store.sf, owner=store.owner, thread_id=store.thread_id, project_id=store.project_id)
            nodes = [PlanNode(node_id="source", worker="temporary", role="reader", task="Read the source", user_goal_ids=["g1"],
                tools=["read_conversation_file"], required_tools=["read_conversation_file"], acceptance="tool_executed", review_answer=True),
                PlanNode(node_id="consumer", worker="temporary", role="calculator", task="Use the reviewed result", user_goal_ids=["g2"],
                    depends_on=["source"], required_dependency_reads=["source"], max_attempts=1,
                    **({"tools": ["read_conversation_file"], "required_tools": ["read_conversation_file"], "acceptance": "tool_executed"}
                        if case == "direct_reader" else {}))]

            async def execute(action):
                return {"state": "succeeded", "data": await delegate("temporary", action["task"],
                    role=action["role"], tool_names=action["tools"])}

            async def run_plan(action):
                return await execute_persisted_plan(action, store=plans, execute_action=execute,
                    node_factory=PlanNode.model_validate, coordination_version=1, contract_ref=control.task_contract_ref)

            first = await asyncio.wait_for(run_plan(PlanInput(operation="plan", nodes=nodes)), 30)
            assert first["status"] == "review_required", first
            viewed = await plans.inspect(first["plan_id"], node_id="source")
            if case == "restored":
                snapshot = await store.snapshot()
                current_approval_runtime.reset(token)
                control = ApprovalRuntime(store, config=snapshot["config"], app_config=cfg,
                    saved=snapshot["runtime"], principal_check=principal_check)
                token = current_approval_runtime.set(control)
                await control.initialize()
                control.research.resume_clock()
                delegate = experts.make_delegate(None, prompts={}, app_config=cfg, model_name="test", middleware=agent.NdtScopeMiddleware,
                    owner=store.owner, thread_id=store.thread_id, approval_runtime=control, research_run=control.research)
            final = await asyncio.wait_for(run_plan(PlanInput(operation="plan", resume_plan_id=first["plan_id"], expected_revision=viewed["revision"],
                reviewed_nodes=[{"node_id": "source", "answer_sha256": sha, "note": "Read the full result and checked source coverage."}])), 30)
            child = next(info for info in control.state["children"].values() if info["budget_goal_ids"] == ["g2"])
            expected_refs = [source_ref] if case == "direct_reader" else [extra_ref] if case == "uncovered" else []
            assert child["input_refs"] == expected_refs
            assert ("read_conversation_file" in child["allowed_tools"]) == (case == "direct_reader")
            result = final["nodes"][-1]
            if case in {"derived", "restored"}:
                assert result["state"] == "review_required", result
                assert result["data"]["answer"] == "The requested doubled count is 34."
            elif case == "unread_dependency":
                assert result["state"] == "blocked" and not result["data"].get("result_ref"), result
                messages = [message for request in model.captured for message in request if isinstance(message, ToolMessage)]
                assert any("required_dependency_reads_incomplete" in message.content for message in messages)
            else:
                assert result["state"] == "blocked", result
                messages = [message for request in model.captured for message in request if isinstance(message, ToolMessage)]
                assert any("incomplete_input_read" in message.content for message in messages)
            raw_reads = [row for row in await store.effect_receipts() if row["tool_name"] == "read_conversation_file"]
            assert len(raw_reads) == 1 and raw_reads[0]["phase_id"] != child["phase_id"]
            assert await store.list() == []
        finally:
            current_approval_runtime.reset(token)
            await engine.dispose()

    asyncio.run(run())


def test_dependency_provenance_is_revalidated_before_worker_tools(tmp_path, monkeypatch):
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)

    async def run():
        engine, store, control = await setup(tmp_path)
        policy = policy_for(store)
        upload = paths.sandbox_uploads_dir(store.thread_id, user_id=store.owner) / "source.txt"
        upload.parent.mkdir(parents=True)
        upload.write_text("Original", encoding="utf-8")
        source = files.describe_conversation_inputs(owner=store.owner, thread_id=store.thread_id,
            request_ref=policy["request_ref"], files=[{"filename": upload.name}])[0]
        control.state["task_policy"] = policy
        control.state["task_contract"] = build_task_contract(policy, inputs=[source])
        await control.bind_task_goals([UserGoal("g1", "Use reviewed text", input_refs=(source["input_ref"],))])
        token = plan_node_acceptance.set({"selected_input_refs": [], "dependency_input_refs": [source["input_ref"]]})
        try:
            validate = lambda: experts._selected_task_inputs(control, ["g1"], store.owner, store.thread_id)
            assert validate() == []
            guard = experts._RequiredDependencyReadGuard(DependencyReadProgress({}), validate_inputs=validate)
            upload.write_text("Changed", encoding="utf-8")
            async def no_dispatch(_):
                pytest.fail("Changed source must not reach the handler")
            with pytest.raises(FileVersionConflict):
                await guard.awrap_tool_call(SimpleNamespace(tool_call={"name": "stage_progress", "id": "complete"}), no_dispatch)
        finally:
            plan_node_acceptance.reset(token)
            await engine.dispose()
    asyncio.run(run())
