"""Real executor/SQLite checks for server-bound input and output destinations."""

import asyncio
import importlib
import json
import sys
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_file_effect_replay_version import invoke_native, request_for
from test_ndt_phase_approvals import approval_reviewer, setup
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt
from test_ndt_task_authorization import policy_for

from app.ndt import agent, experts
from app.ndt import conversation_files as files
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, plan_node_acceptance
from app.ndt.delivery_goals import UserGoal
from app.ndt.task_contract import build_task_contract, project_read_scope
from deerflow.config.checkpointer_config import CheckpointerConfig
from deerflow.config.paths import Paths
from deerflow.runtime.user_context import require_current_user
from deerflow.sandbox.file_versions import FileVersionConflict


def delegation_runtime():
    return SimpleNamespace(tool_call_id="assigned", context={}, config={}, state={"messages": [AIMessage(content="", tool_calls=[
        {"id": "assigned", "name": "ndt_action", "args": {"action": {"user_goal_ids": ["goal"]}}}])]})


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["same", "changed", "pending", "old_pending", "prior_snapshot", "handoff", "different"])
async def test_new_worker_cannot_recreate_a_named_task_output_after_an_interruption(tmp_path, monkeypatch, mode):
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)
    engine, store, old = await setup(tmp_path)
    policy = policy_for(store)

    async def principal(_):
        return require_current_user()

    control = ApprovalRuntime(store, config=old.config, app_config=old.app_config, task_policy=policy,
        task_contract=build_task_contract(policy), principal_check=principal)
    try:
        await control.initialize()
        control.research.resume_clock()
        await control.bind_task_goals([UserGoal(key, "保存 " + name, need="self_contained",
            output="answer", operation="compose", delivery_target={"kind": "conversation_file", "filename": name})
            for key, name in [("goal", "schedule.txt"), ("other", "minutes.txt")]])
        tool = files.write_conversation_file
        first = await control.child(key="first", assignment="保存日程", tools=[tool.name])
        first.info["budget_goal_ids"] = ["goal"]
        args = {"filename": "schedule.txt", "content": "Morning"}
        effects = []
        request = request_for(store, first, tool, "save", args, paths)
        pending = mode in {"pending", "old_pending"}
        if pending:
            from app.ndt.approvals import digest
            bound = await first.binding(request.tool_call, runtime=request.runtime)
            call_id = digest([store.run_id, first.phase_id, "save"])
            assert await ApprovalMiddleware(control, child=first)._reserve_effect(request.tool_call, call_id, bound, object()) is None
        else:
            result = await invoke_native(control, first, request, effects)
            proof = json.loads(result.content)["conversation_output"]
        # The file write is durable before a worker's stage report. Restore
        # here to model a disconnect at that boundary and a new assignment.
        snapshot = await store.snapshot()
        if mode == "prior_snapshot":
            snapshot["runtime"]["effect_slots"].clear()
        elif mode == "old_pending":
            for slot in snapshot["runtime"]["effect_slots"].values():
                slot.pop("named_file", None)
        control = ApprovalRuntime(store, config=snapshot["config"], app_config=old.app_config,
            saved=snapshot["runtime"], principal_check=principal)
        await control.initialize()
        control.research.resume_clock()
        second = await control.child(key="second", assignment="继续原任务", tools=[tool.name])
        second.info["budget_goal_ids"] = ["other" if mode == "different" else "goal"]
        if mode == "different":
            args = {"filename": "minutes.txt", "content": "Minutes"}
        if mode in {"changed", "handoff"}:
            args = {**args, "content": "Afternoon"}
        if mode == "handoff":
            second.info["input_output_versions"] = {proof["output_ref"]: proof["content_hash"]}
            args.update(output_ref=proof["output_ref"], expected_hash=proof["content_hash"])
        retry = await invoke_native(control, second, request_for(store, second, tool, "retry", args, paths), effects)
        outputs = await control.conversation_outputs()
        if mode in {"different", "handoff"}:
            assert retry.status == "success" and effects == ["save", "retry"]
            assert len(outputs) == (2 if mode == "different" else 1)
            if mode == "handoff":
                assert outputs[0]["output_ref"] == proof["output_ref"] and outputs[0]["content_hash"] != proof["content_hash"]
        else:
            assert retry.status == "error"
            assert json.loads(retry.content)["reason"] == ("unknown_effect" if pending else "existing_task_output")
            assert "output_ref" not in retry.content and "Morning" not in retry.content
            assert effects == ([] if pending else ["save"])
            assert len(outputs) == len(effects)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("worker,selection", [
    ("ndt-data-analyst", "bound"),
    ("ndt-data-analyst", "unbound"),
    ("ndt-data-analyst", "project_with_bound_attachment"),
    ("ndt-data-analyst", "project_without_read_grant"),
    ("temporary", "bound"),
    ("temporary", "unbound"),
    ("temporary", "private_library_selected"),
    ("temporary", "plan_reader"),
])
def test_direct_worker_gets_reader_only_for_task_bound_inputs(tmp_path, ndt, monkeypatch, worker, selection):
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)
    expected_reader = selection != "unbound"

    async def run():
        engine, store, old = await setup(tmp_path)
        store = type(store)(store.sf, owner=store.owner, thread_id=store.thread_id,
            project_id=ndt.project_id, run_id=f"{store.run_id}-project")
        cfg = _make_app_config([_make_model("test", supports_thinking=False)])
        policy = policy_for(store)
        upload = paths.sandbox_uploads_dir(store.thread_id, user_id=store.owner) / "source.txt"
        upload.parent.mkdir(parents=True)
        upload.write_text("Fixed private input.", encoding="utf-8")
        source = files.describe_conversation_inputs(owner=store.owner, thread_id=store.thread_id,
            request_ref=policy["request_ref"], files=[{"filename": upload.name}])[0]
        selected_refs = (source["input_ref"],) if expected_reader else ()

        async def principal_check(policy):
            return require_current_user()

        config = {**old.config, "context": {**old.config["context"], "project_id": store.project_id}}
        control = ApprovalRuntime(store, config=config, app_config=cfg, task_policy=policy,
            task_contract=build_task_contract(policy, inputs=[source]), principal_check=principal_check)
        control.lead_model = approval_reviewer()
        try:
            await control.initialize()
            need = "provided_material" if selected_refs else "other_deliverable"
            if selection in {"project_with_bound_attachment", "project_without_read_grant"}:
                need = "project"
            grants = ({"project_reads": ["search_private_knowledge", "read_private_evidence"]}
                      if selection == "project_with_bound_attachment" else {})
            await control.bind_task_goals([UserGoal(id="goal", text="核对既有信息", need=need, constraints=grants,
                output="answer", operation="read" if selected_refs else "compose", input_refs=selected_refs,
                delivery_target={"kind": "message"})])
            control.research.resume_clock()
            responses = [AIMessage(content="交回结果。")]
            if expected_reader:
                responses.insert(0, AIMessage(content="", tool_calls=[{
                    "id": "scoped-source", "name": "read_conversation_file", "args": {"input_ref": source["input_ref"]}}]))
            model = CaptureModel(responses=responses)
            operations = type(ndt)(ndt.datasets, ndt.sf, thread_id=store.thread_id, project_id=store.project_id)
            delegate, _ = real_delegate(operations, monkeypatch, model, approval_runtime=control, research_run=control.research)
            options = {"role": "汇总助手"} if worker == "temporary" else {}
            if selection == "private_library_selected":
                options["tool_names"] = ("search_private_knowledge", "read_private_evidence")
            if selection == "plan_reader":
                options["tool_names"] = ("read_conversation_file",)
                token = plan_node_acceptance.set({"review_scope": {"node_id": "source", "task": "核对既有信息", "user_goal_ids": ["goal"]},
                    "required_operations": [], "required_tools": ["read_conversation_file"], "selected_input_refs": list(selected_refs)})
            try:
                await asyncio.wait_for(delegate(worker, "核对既有信息", runtime=delegation_runtime(), **options), 25)
            finally:
                if selection == "plan_reader":
                    plan_node_acceptance.reset(token)
            (child,) = control.state["children"].values()
            assert ("read_conversation_file" in child["allowed_tools"]) is expected_reader
            library_tools = {"search_private_knowledge", "read_private_evidence"} & set(child["allowed_tools"])
            if selection == "project_with_bound_attachment":
                assert library_tools == {"search_private_knowledge", "read_private_evidence"}
            elif expected_reader:
                assert not library_tools
            if selection in {"project_with_bound_attachment", "project_without_read_grant"}:
                assert "ndt_action" not in child["allowed_tools"]
            receipts = await store.effect_receipts()
            reads = [r for r in receipts if r["tool_name"] == "read_conversation_file"]
            assert bool(reads) is expected_reader
            if expected_reader:
                assert files.conversation_input_coverage(source, reads, owner=store.owner, thread_id=store.thread_id,
                    project_id=store.project_id, run_id=store.run_id, phase_ids={child["phase_id"]})["complete"]
            assert await store.list() == []
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_project_read_scope_follows_user_sources_across_mixed_assignments():
    project = {"id": "g1", "text": "核验在册件与附件是否相符", "need": "project", "output": "answer",
               "operation": "compute", "input_refs": ["attachment"], "outcome_basis": "再检查软件目录"}
    note = dict(project, id="g2", need="provided_material")
    contract = {"state": "ready", "goals": [project, note]}
    assert project_read_scope(contract, ["g1", "g2"]) == set()
    project["constraints"] = {"project_reads": ["project"]}
    assert project_read_scope(contract, ["g1", "g2"]) == {"project"}
    project.update(text="统计数据集数量", worker_context=["仅可查询本工程和所附清单"])
    project["constraints"] = {"project_reads": ["datasets"]}
    bound = project_read_scope(contract, ["g1"])
    assert "datasets" in bound and not bound.intersection({"software_catalog", "capabilities"})
    project.update(text="请列出本工程可用的软件目录", worker_context=[], constraints={})
    assert project_read_scope(contract, ["g1"]) == set()
    project.update(output="analysis", text="运行提交的信号分析", worker_context=["本地数据没有时间列"])
    assert project_read_scope(contract, ["g1"]) == set()
    project.update(worker_context=["当前系统缺少检测插件"], constraints={"project_reads": ["capabilities"]})
    assert project_read_scope(contract, ["g1"]) == {"capabilities"}
    project.update(worker_context=["解释“当前系统缺少检测插件”的报错"], constraints={})
    assert project_read_scope(contract, ["g1"]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["search_private_knowledge", "alias", "datasets", "analyses", "deliverables", "published_results",
                                      "capabilities", "software_catalog", "sdk_before_project", "sdk_before_datasets",
                                      "web_search", "web_fetch", "project", "unscoped_project", "unscoped_capabilities", "unscoped_software_catalog"])
async def test_scoped_source_rejects_other_queries_from_saved_worker_grant(tmp_path, ndt, monkeypatch, operation):
    web = operation in {"web_search", "web_fetch"}
    tool_name = operation if web or operation == "search_private_knowledge" else "ndt_action"
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)
    engine, store, old = await setup(tmp_path)
    policy = policy_for(store)
    upload = paths.sandbox_uploads_dir(store.thread_id, user_id=store.owner) / "source.txt"
    upload.parent.mkdir(parents=True)
    upload.write_text("Use this source.", encoding="utf-8")
    source, = files.describe_conversation_inputs(owner=store.owner, thread_id=store.thread_id,
        request_ref=policy["request_ref"], files=[{"filename": upload.name}])

    async def principal_check(_):
        return require_current_user()

    steps = []

    async def search(**kwargs):
        """Record whether the knowledge library was reached."""
        steps.append(kwargs)
        return {"results": []}

    scope = ApprovalRuntime(store, config=old.config, app_config=old.app_config, task_policy=policy,
        task_contract=build_task_contract(policy, inputs=[source]), principal_check=principal_check)
    try:
        await scope.initialize()
        if web:
            question, reason = "请阅读 https://docs.example.org/alpha 核对发布日期", "web_source_scope"
            goals = [UserGoal("goal", question, need="public_source", output="answer", operation="read"),
                     UserGoal("other", "请阅读 https://docs.example.org/beta", need="public_source", output="answer", operation="read")]
        elif operation in {"search_private_knowledge", "alias"}:
            question, reason = "Summarize the attached file.", "attachment_source_only"
            goals = [UserGoal("goal", question, need="provided_material", output="answer", operation="read", input_refs=(source["input_ref"],))]
        elif operation in {"capabilities", "software_catalog"} or operation.startswith("unscoped_"):
            scoped = not operation.startswith("unscoped_")
            operation = operation.removeprefix("unscoped_")
            question = "读取在册件并与上传的清单比对"
            reason = "project_registration_only" if scoped else "project_source_scope"
            goals = [UserGoal("goal", question, need="project", output="answer", operation="read", input_refs=(source["input_ref"],),
                              constraints={"project_reads": ["project"]} if scoped else {})]
        elif operation.startswith("sdk_before_"):
            question, reason = "计算回波特征。当前平台未配置声学 SDK。", "project_source_scope"
            operation = operation.removeprefix("sdk_before_")
            goals = [UserGoal("goal", question, need="project", output="analysis", operation="compute")]
        else:
            common = ("限当前项目登记及已发布成果，分别核实",)
            registration, publication = "登记员检查在册试件的编号", "审阅人统计已发布成果"
            question = publication if operation == "project" else registration
            reason = "project_source_scope" if operation == "project" else "project_registration_only"
            goals = [UserGoal(gid, text, need="project", output="answer", operation="read", worker_context=common,
                              constraints={"project_reads": [read]}) for gid, text, read in (
                ("goal" if operation == "project" else "other", publication, "published_results"),
                ("other" if operation == "project" else "goal", registration, "project"))]
        await scope.bind_task_goals(goals)
        child = await scope.child(key="saved-worker", assignment=question, tools=[tool_name])
        child.info["budget_goal_ids"] = ["goal"]
        await scope.persist()
        snapshot = await store.snapshot()
        scope = ApprovalRuntime(store, config=snapshot["config"], app_config=old.app_config,
            saved=snapshot["runtime"], principal_check=principal_check)
        await scope.initialize()
        child = await scope.child(key="saved-worker", assignment=question, tools=[tool_name])
        scope.research.resume_clock()
        args = {"query": upload.name} if tool_name == "search_private_knowledge" else {
            "action": {"operation": "search_private_knowledge", "search": {"query": upload.name}}}
        if web:
            args = {"url": "https://docs.example.org/beta"} if operation == "web_fetch" else {"query": "other sources"}
        elif operation not in {"search_private_knowledge", "alias"}:
            args = {"action": {"operation": operation}}
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[
            {"id": "library-call", "name": tool_name, "args": args}]), AIMessage(content="Finished.")])
        tool = StructuredTool.from_function(coroutine=search, name=tool_name)
        runner = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(scope, child=child)])
        result = await runner.ainvoke({"messages": [HumanMessage(content=question)]})
        denial = next(message for message in result["messages"] if isinstance(message, ToolMessage))
        assert denial.status == "error"
        data = json.loads(denial.content)
        assert data["reason"] == reason
        assert data["effect_status"] == "not_started"
        assert not steps and not await store.list()
    finally:
        await engine.dispose()


@pytest.mark.parametrize("changed", [False, True, "cache"])
def test_real_worker_pins_input_and_destination_across_sqlite_approval_resume(tmp_path, ndt, monkeypatch, changed):
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    executor = importlib.import_module("deerflow.subagents.executor")
    for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
        monkeypatch.setattr(experts, name, getattr(executor, name))
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)
    models, effects = [], []
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: models[0])

    async def record_auxiliary(value: str):
        """Record an approved auxiliary result."""
        effects.append(value)
        return {"status": "succeeded"}

    remote = StructuredTool.from_function(coroutine=record_auxiliary)

    async def run():
        engine, store, old = await setup(tmp_path)
        cfg = _make_app_config([_make_model("test", supports_thinking=False)])
        cfg.checkpointer = CheckpointerConfig(type="sqlite", connection_string=str(tmp_path / "checkpoints.db"))
        policy = policy_for(store)
        upload = paths.sandbox_uploads_dir(store.thread_id, user_id=store.owner) / "source.txt"
        upload.parent.mkdir(parents=True)
        upload.write_text("Private input unique body", encoding="utf-8")
        source = files.describe_conversation_inputs(owner=store.owner, thread_id=store.thread_id,
            request_ref=policy["request_ref"], files=[{"filename": upload.name}])[0]

        async def principal_check(policy):
            return require_current_user()

        def delegate_for(control):
            return experts.make_delegate(None, prompts={}, app_config=cfg, model_name="test", middleware=agent.NdtScopeMiddleware,
                owner=store.owner, thread_id=store.thread_id, approval_runtime=control, research_run=control.research, integrations=[remote])

        control = ApprovalRuntime(store, config=old.config, app_config=cfg, task_policy=policy,
            task_contract=build_task_contract(policy, inputs=[source]), principal_check=principal_check)
        control.lead_model = approval_reviewer()
        try:
            await control.initialize()
            await control.bind_task_goals([UserGoal(id="goal", text="读取已提供材料", need="provided_material",
                output="answer", operation="read", input_refs=(source["input_ref"],),
                delivery_target={"kind": "conversation_file", "filename": "summary.txt"} if changed == "cache" else {"kind": "message"})])
            control.research.resume_clock()
            responses = [
                AIMessage(content="", tool_calls=[{"id": "source-read", "name": "read_conversation_file", "args": {"input_ref": source["input_ref"]}}]),
                AIMessage(content="", tool_calls=[{"id": "aux", "name": "record_auxiliary", "args": {"value": "confirmed"}}]),
                AIMessage(content="", tool_calls=[{"id": "handoff", "name": "stage_progress", "args": {"outcome": "complete", "summary": "完成读取并登记。", "remaining": []}}]),
                AIMessage(content="已交回。"),
            ]
            if changed == "cache":
                responses[1] = AIMessage(content="", tool_calls=[{"id": "save", "name": "write_conversation_file",
                    "args": {"filename": "summary.txt", "content": "已读取材料的保存结果"}}])
            model = CaptureModel(responses=responses)
            models[:] = [model]
            call = dict(role="资料读取", tool_names=("read_conversation_file", "record_auxiliary", "write_conversation_file"), runtime=delegation_runtime())
            active_delegate = delegate_for(control)
            paused = await asyncio.wait_for(active_delegate("temporary", "读取绑定材料并登记辅助记录", **call), 30)
            if changed == "cache":
                assert paused["execution_status"] == "completed", paused
                sent = len(model.captured)
                cached = await active_delegate("temporary", "读取绑定材料并登记辅助记录", **call)
                assert cached["execution_status"] == "completed" and len(model.captured) == sent, cached
                upload.write_text("Changed after completed cached task", encoding="utf-8")
                with pytest.raises(FileVersionConflict):
                    await active_delegate("temporary", "读取绑定材料并登记辅助记录", **call)
                assert len(model.captured) == sent and effects == []
                return
            assert paused["execution_status"] == "waiting_approval", paused
            phase = paused["delegation_receipt"]["delegation_id"]
            child = control.state["children"][phase]
            assert child["input_versions"] == {source["input_ref"]: source["content_hash"]}
            assert child["input_refs"] == [source["input_ref"]]
            initial_prompt = json.dumps([m.model_dump(mode="json") for m in model.captured[0]], ensure_ascii=False)
            assert source["input_ref"] in initial_prompt and 'delivery_target' in initial_prompt
            assert "Private input unique body" not in initial_prompt
            reads = [row for row in await store.effect_receipts() if row["tool_name"] == "read_conversation_file"]
            assert files.conversation_input_coverage(source, reads, owner=store.owner, thread_id=store.thread_id,
                project_id=store.project_id, run_id=store.run_id, phase_ids={phase})["complete"]
            pending = (await store.list())[0]
            await control.finish_segment()
            await store.decide(pending["approval_id"], revision=pending["revision"], option_id="once", idempotency_key="decision")
            if changed:
                upload.write_text("External changed source", encoding="utf-8")
            snapshot = await store.snapshot()
            restored = ApprovalRuntime(store, config=snapshot["config"], app_config=cfg, saved=snapshot["runtime"], principal_check=principal_check)
            restored.lead_model = approval_reviewer()
            await restored.initialize()
            restored.research.resume_clock()
            sent = len(model.captured)
            if changed:
                with pytest.raises(FileVersionConflict):
                    await delegate_for(restored)("temporary", "读取绑定材料并登记辅助记录", **call)
                assert len(model.captured) == sent and effects == []
            else:
                finished = await asyncio.wait_for(delegate_for(restored)("temporary", "读取绑定材料并登记辅助记录", **call), 30)
                assert finished["execution_status"] == "completed", finished
                assert finished["delegation_receipt"]["delegation_id"] == phase
                assert effects == ["confirmed"]
            assert restored.state["children"][phase]["input_versions"] == child["input_versions"]
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("stale", [False, True])
def test_plan_expected_output_version_checked_before_worker_or_cache(tmp_path, ndt, monkeypatch, stale):
    from test_ndt_conversation_output_identity import write
    from test_ndt_task_output_resume import scripted

    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    executor = importlib.import_module("deerflow.subagents.executor")
    for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
        monkeypatch.setattr(experts, name, getattr(executor, name))
    model = scripted([{"id": "produce", "name": "write_conversation_file", "args": {"filename": "note.md", "content": "Original"}}])
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: model)
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)

    async def run():
        engine, store, old = await setup(tmp_path)
        async def principal_check(policy):
            return require_current_user()
        cfg = _make_app_config([_make_model("test", supports_thinking=False)])
        control = ApprovalRuntime(store, config=old.config, app_config=cfg,
            task_policy=policy_for(store), principal_check=principal_check)
        try:
            await control.initialize()
            control.research.resume_clock()
            delegate = experts.make_delegate(None, prompts={}, app_config=cfg, model_name="test", middleware=agent.NdtScopeMiddleware,
                owner=store.owner, thread_id=store.thread_id, approval_runtime=control, research_run=control.research)
            produced = await delegate("temporary", "生成所需文稿", role="起草", tool_names=("write_conversation_file",))
            assert produced["execution_status"] == "completed", produced
            first = (await control.conversation_outputs())[0]
            if stale:
                _, _, row = write(control, text="Changed", outputs=[first], output_ref=first["output_ref"], call="revision")
                await store.record_call(row["call_id"], **{k: row[k] for k in ("phase_id", "tool_name", "arguments_hash", "state", "response")})
            before_children, before_calls = set(control.state["children"]), len(model.captured)
            token = plan_node_acceptance.set({"review_scope": {"task": "检查上游文件"}, "output_refs": [first["output_ref"]], "expected_output_bindings": [
                {"upstream_node_id": "producer", "source_attempt": 1, "output_ref": first["output_ref"], "content_hash": first["content_hash"]}]})
            try:
                if stale:
                    with pytest.raises(PermissionError, match="版本已变化"):
                        await delegate("temporary", "检查上游文件", role="读取", tool_names=("read_conversation_file",))
                    assert set(control.state["children"]) == before_children and len(model.captured) == before_calls
                else:
                    model.responses = scripted([{"id": "consume", "name": "read_conversation_file", "args": {
                        "output_ref": first["output_ref"], "expected_hash": first["content_hash"]}}]).responses
                    model.i = 0
                    consumed = await delegate("temporary", "检查上游文件", role="读取", tool_names=("read_conversation_file",))
                    assert consumed["execution_status"] == "completed", consumed
                    assert len(control.state["children"]) == len(before_children) + 1
                    assert len(model.captured) > before_calls
            finally:
                plan_node_acceptance.reset(token)
        finally:
            await engine.dispose()
    asyncio.run(run())
