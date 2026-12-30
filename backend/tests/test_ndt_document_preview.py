"""Preview intent is server-bound read-only scope, not a saved-report exemption."""

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import ValidationError
from test_ndt_iae_inputs import upload_iae_pair
from test_ndt_orchestration import config, schema_operations
from test_ndt_phase_approvals import approval_review, setup
from test_ndt_report_recovery import tool_message
from test_ndt_report_validation import create, receipt
from test_ndt_result_references import seed_results, snapshot
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_sdk_plugins import analyze, install_plugin
from test_ndt_software import SOFTWARE
from test_ndt_software import software_gateway as software_gateway
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import call
from test_ndt_stage7 import ndt as ndt
from test_ndt_web_switch import public_tools

from app.gateway import approval_service, services
from app.gateway.routers import ndt_datasets
from app.ndt import agent
from app.ndt.analysis.worker import NativeAnalysisWorker
from app.ndt.approval_review import review_child_request
from app.ndt.approval_store import ApprovalConflict, ApprovalStore
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, PreviewStageProgress, StageProgress, checkpoint_resume_input, public_approval
from app.ndt.json_utils import canonical_json_hash
from app.ndt.repositories import NdtRepository
from app.ndt.schemas import NdtDeliverableCreateRequest
from app.ndt.tools import PREVIEW_OPERATIONS, NdtTools
from deerflow.config.agents_config import AgentConfig

PREVIEW = ':::ndt-document{kind="report"}\n# 检测报告（未保存草稿）\n\n## 检测结果\n请补充已发布检测结果。\n\n## 检测结论\n待补充。\n:::'


@pytest.mark.parametrize("value", [False, True])
def test_preview_flag_is_typed_mirrored_and_disables_web(value):
    state = {}
    services.merge_run_context_overrides(state, {"ndt_document_preview": value, "ndt_web_search_enabled": True})
    services.apply_execution_mode_budget(state, None)
    assert state["context"]["ndt_document_preview"] is value
    assert state["configurable"]["ndt_document_preview"] is value
    assert state["context"]["ndt_web_search_enabled"] is (not value)


def test_preview_defaults_false_and_rejects_untyped_values():
    state = {}
    services.apply_execution_mode_budget(state, None)
    assert state["context"]["ndt_document_preview"] is False
    for value in ("true", "false", 1, [], {}):
        with pytest.raises(HTTPException, match="boolean"):
            services.apply_execution_mode_budget({"context": {"ndt_document_preview": value}}, None)


@pytest.mark.parametrize(("options", "expected"), [
    ({}, (True, True, False)),
    ({"ndt_document_preview": True}, (False, True, True)),
    ({"ndt_web_search_enabled": False, "ndt_auto_approve_tools": False}, (False, False, False)),
])
def test_start_run_persists_effective_ndt_options(monkeypatch, options, expected):
    from deerflow.runtime.runs.manager import RunManager

    async def exercise():
        manager = RunManager()
        manager.create_or_reject = AsyncMock(wraps=manager.create_or_reject)
        context = SimpleNamespace(thread_store=SimpleNamespace(get=AsyncMock(return_value=None), create=AsyncMock()),
                                  app_config=config())
        monkeypatch.setattr(services, "get_stream_bridge", lambda _: None)
        monkeypatch.setattr(services, "get_run_manager", lambda _: manager)
        monkeypatch.setattr(services, "get_run_context", lambda _: context)
        monkeypatch.setattr(services, "ndt_bound_project", AsyncMock(return_value=None))
        monkeypatch.setattr(services, "resolve_agent_factory", lambda *a, **k: None)
        monkeypatch.setattr(services, "run_agent", AsyncMock())
        prepare = AsyncMock(return_value=context)
        monkeypatch.setattr(approval_service, "prepare_controller", prepare)
        request = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(id="owner-a", token_version=0)))
        body = SimpleNamespace(config=None, metadata={"ndt_document_preview": False}, assistant_id="ndt", context={
            "project_id": "project", "ndt_mode": "report", **options},
            input={"messages": [{"role": "user", "content": "生成报告预览"}]},
            on_disconnect="continue", multitask_strategy="reject", stream_mode=["messages"], stream_subgraphs=True,
            interrupt_before=None, interrupt_after=None)
        record = await services.start_run(body, "thread", request)
        await record.task
        keys = ("ndt_web_search_enabled", "ndt_auto_approve_tools", "ndt_document_preview")
        metadata = manager.create_or_reject.call_args.kwargs["metadata"]
        run_config = services.run_agent.call_args.kwargs["config"]
        assert tuple(metadata[key] for key in keys) == expected
        assert all(tuple(run_config[container][key] for key in keys) == expected for container in ("context", "configurable"))
        assert prepare.call_args.args[1] is run_config
    asyncio.run(exercise())


@pytest.mark.parametrize("mode", ["report", "analysis"])
def test_lead_preview_scope_exposes_no_mutations_or_external_tools(ndt, monkeypatch, mode):
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda *a: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "create_chat_model", lambda **k: CaptureModel(responses=[AIMessage(content="ready")]))
    monkeypatch.setattr(agent, "external_tools", lambda _: public_tools())
    monkeypatch.setattr(agent, "_create_summarization_middleware", lambda **kwargs: None)
    monkeypatch.setattr(agent, "build_ndt_orchestrator", lambda **kwargs: kwargs)
    graph = agent.make_ndt_agent({"context": {"project_id": ndt.project_id, "thread_id": "preview",
        "ndt_mode": mode, "ndt_document_preview": True, "ndt_web_search_enabled": True}}, app_config=config())
    prompt, tools = graph["system_prompt"], graph["tools"]
    context = next(m for m in graph["middleware"] if isinstance(m, agent.NdtDynamicContextMiddleware))
    notes = "\n".join(context.instructions)
    assert not {"web_search", "web_fetch"} & {tool.name for tool in tools}
    assert {tool.name for tool in tools} == {"delegate_expert", "create_plan", "inspect_plan", "resume_plan",
                                           "ask_clarification", "read_knowledge_handoff"}
    assert "仅预览正文" not in prompt
    assert "仅预览正文" in notes and "尚未保存" in notes


def test_preview_mutations_are_denied_even_outside_model_schema(ndt):
    async def exercise():
        preview = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id, preview_only=True)
        assert schema_operations(preview.tool()) <= PREVIEW_OPERATIONS
        assert not {"draft_create", "draft_update", "submit", "result_publish", "delegate_temporary"} & schema_operations(preview.tool())
        before = await snapshot(ndt)
        preview.dispatch = AsyncMock(side_effect=AssertionError("Mutation reached dispatch"))
        actions = [create(), {"operation": "draft_update", "deliverable_id": "absent", "draft": {"expected_version": 1, "content": "no"}, "idempotency_key": "update"},
            {"operation": "result_publish", "analysis_id": "absent", "target_project_id": ndt.project_id, "idempotency_key": "publish"},
            {"operation": "submit", "request": {"dataset_id": "absent", "dataset_version": 1, "raw_sha256": "a"*64, "recipe_id": "test", "recipe_version": "1"}, "idempotency_key": "submit"},
            {"operation": "delegate_temporary", "role": "writer", "task": "write"}]
        for action in actions:
            result = await preview.execute(action)
            assert (result["state"], result["error_code"], result["effect_status"]) == ("failed", "permission_denied", "not_started")
        preview.dispatch.assert_not_awaited()
        assert await snapshot(ndt) == before
    asyncio.run(exercise())


@pytest.mark.parametrize("preview_only", [False, True])
def test_reading_unpublished_old_report_is_observation_only_in_preview(ndt, preview_only):
    async def exercise():
        saved = await ndt.datasets.projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest(kind="report", title="Existing draft", content="No published result"), idempotency_key="old")
        ndt.preview_only = preview_only
        result = await ndt.execute({"operation": "draft_read", "deliverable_id": saved.deliverable_id})
        response = await receipt(ndt, [result])
        response["answer"] = PREVIEW
        reviewed = await ndt.review_report_delivery(response)
        key = "report_source_observations"
        assert reviewed[key]["status"] == "needs_revision" and not reviewed[key]["write_attempted"]
        assert "report_publication_required" in reviewed[key]["reviews"][0]["issues"]
        assert reviewed["answer"] == PREVIEW and "report_delivery" not in reviewed
        assert await ndt.report_delivery_from_messages([HumanMessage(content="preview"), tool_message(result)]) is None
    asyncio.run(exercise())


@pytest.fixture
def finished_iae(software_gateway, ndt, tmp_path, monkeypatch):
    monkeypatch.setenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR", str(tmp_path))
    install_plugin("iae")
    upload = upload_iae_pair(software_gateway)
    assert upload.status_code == 200, upload.text
    package = next(item for item in software_gateway.client.get(SOFTWARE).json() if item["software_id"] == "iae")
    ndt.software_skills = {}
    job = analyze(software_gateway, ndt, upload.json(), package, conversation=True)
    worker = NativeAnalysisWorker(
        software_gateway.session_factory, software_gateway.paths, lambda _owner: ndt_datasets.get_dataset_service(),
    )
    assert asyncio.run(worker.run_once())
    return job["analysis_id"]


@pytest.mark.parametrize("writer_supplies_body", [True, False])
def test_analysis_conversation_can_draft_a_report_without_publishing_iae_result(ndt, finished_iae, monkeypatch, writer_supplies_body):
    action = {"operation": "result", "analysis_id": finished_iae}
    result = call(ndt, **action)
    assert result["data"]["state"] == "succeeded" and result["data"]["iae_result"]["axes"]

    question = "请根据刚才的冲击回波分析出一份报告"
    writer_answer = PREVIEW if writer_supplies_body else "我已生成报告，请查看。"
    lead = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "classify-report", "args": {
            "kind": "route", "routes": [{"role": "outcome", "outcome_basis": "需要回答本项问题或制作请求的成果", "task": question, "need": "project", "output": "report", "operation": "preview"}],
        }}]),
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "draft-report", "args": {"action": {
            "operation": "delegate", "expert": "ndt-report-writer", "task": question, "user_goal_ids": ["g1"],
        }}}]),
        AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "review-report", "args": {
            "kind": "formal_document", "goal_results": [{
                "goal_id": "g1", "answer": writer_answer, "status": "completed", "source_call_ids": ["draft-report"],
            }],
        }}]),
    ])
    writer = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "list_published_results", "id": "read-published", "args": {}}]),
        AIMessage(content=writer_answer),
    ])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, writer)
    graph = create_agent(lead, tools=[ndt.tool(allowed_operations={"delegate", "plan"})], middleware=[
        agent.FormalDraftDelegationMiddleware(operations=ndt, mode="analysis", project_intake=True),
    ])
    history = [
        HumanMessage(content="查看刚才的冲击回波分析结果"),
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "read-iae", "args": {"action": action}}]),
        ToolMessage(name="ndt_action", tool_call_id="read-iae", content=json.dumps(result)),
        AIMessage(content="冲击回波分析完成，图件可查看。"),
        HumanMessage(content=question),
    ]
    response = asyncio.run(graph.ainvoke({"messages": history}, {"recursion_limit": 12}))["messages"]
    report = response[-1]
    if writer_supplies_body:
        assert "## 检测结果\n请补充已发布检测结果。" in report.text
        assert ':::ndt-document{kind="report"' in report.text
    else:
        assert "没有已发布的检测结果" in report.text
        next_step = report.text.split("没有已发布的检测结果", 1)[1]
        assert "发布" in next_step or "推送" in next_step
        assert writer_answer not in report.text
        assert not report.additional_kwargs.get("ndt_delivery_failed")
    published = next(message for messages in writer.captured for message in messages
                     if isinstance(message, ToolMessage) and message.tool_call_id == "read-published")
    assert json.loads(published.text)["data"] == []
    audit = asyncio.run(ndt.trace())
    assert not any(row["operation"] in {"draft_create", "draft_update", "result_publish"} for row in audit)


@pytest.mark.asyncio
async def test_iae_report_source_uses_audit_from_current_thread_only(ndt, finished_iae):
    from app.ndt.report_sources import find_report_analysis_source

    sibling = NdtTools(ndt.datasets, ndt.sf, thread_id="other-thread", project_id=ndt.project_id)
    action = {"operation": "result", "analysis_id": finished_iae}
    receipt = await sibling.execute(action)
    assert receipt["state"] == "succeeded" and receipt["data"]["state"] == "succeeded"
    question = "用刚才分析的数据起草检测报告"
    assert await find_report_analysis_source(ndt, question) is None
    own_receipt = await ndt.execute(action)
    assert own_receipt["state"] == "succeeded"
    source, _ = await find_report_analysis_source(ndt, question)
    assert (source.analysis_id, source.result_id, source.output_sha256) == (
        finished_iae, own_receipt["data"]["result_id"], own_receipt["data"]["output_sha256"],
    )
    assert (await find_report_analysis_source(ndt, f"请根据结果 {source.result_id} 起草报告"))[0] == source


@pytest.mark.asyncio
@pytest.mark.parametrize("already_published, publication_forbidden", [(False, False), (True, False), (False, True)])
async def test_iae_report_uses_one_confirmed_publication_and_resumes_same_run(
    ndt, finished_iae, already_published, publication_forbidden, tmp_path, monkeypatch,
):
    receipt = await ndt.execute({"operation": "result", "analysis_id": finished_iae})
    result_id = receipt["data"]["result_id"]
    _, unrelated_id, _ = await seed_results(ndt)
    publish_action = {"operation": "result_publish", "analysis_id": finished_iae, "target_project_id": ndt.project_id,
                      "idempotency_key": f"report-source:{result_id}"}
    if already_published:
        existing = await ndt.execute(publish_action)
        assert existing["state"] == "succeeded", existing

    question = ("不要发布项目结果，请用本会话已有的 IAE 数据出报告" if publication_forbidden
                else "请用当前对话中刚分析的这份数据出一份报告")
    body = "# 冲击回波检测报告\n\n## 检测结果\n已读取发布的冲击回波图件。工程判定待复核。"
    report = f':::ndt-document{{kind="report"}}\n{body}\n:::'

    def tool_call(name, call_id, args):
        return AIMessage(content="", tool_calls=[{"name": name, "id": call_id, "args": args}])

    def progress(call_id, summary, **extra):
        return tool_call("stage_progress", call_id, {"outcome": "complete", "remaining": [], "summary": summary, **extra})

    class Writer(CaptureModel):
        def _generate(self, messages, *args, **kwargs):
            for msg in messages:
                if isinstance(msg, ToolMessage) and msg.tool_call_id == "read-bound-result":
                    result = json.loads(msg.text)
                    source, = result["data"]
                    assert source["source_result_id"] == result_id and source["published_result_id"] != unrelated_id
                    self.responses[self.i] = progress("deliver-report", "已起草待复核的报告。", document_body=body,
                        preview_sources={"source_action_ids": [result["action_id"]], "published_result_ids": [source["published_result_id"]]})
            return super()._generate(messages, *args, **kwargs)

    class Lead(CaptureModel):
        def _generate(self, messages, *args, **kwargs):
            for msg in messages:
                if not isinstance(msg, ToolMessage) or msg.name != "ndt_action":
                    continue
                response = json.loads(msg.text)
                if (response.get("data") or {}).get("schema_version") == "ndt-execution-plan-v1":
                    self.responses[self.i] = tool_call("ndt_delivery", "review-report", {"kind": "formal_document", "goal_results": [
                        {"goal_id": "g1", "answer": report, "status": "completed", "source_call_ids": [msg.tool_call_id]},
                    ]})
            return super()._generate(messages, *args, **kwargs)

    writer = Writer(responses=[tool_call("list_published_results", "read-bound-result", {}),
                               AIMessage(content="waiting for validated result")])
    lead = Lead(responses=[tool_call("ndt_delivery", "route-report", {"kind": "route", "routes": [{
        "role": "outcome", "outcome_basis": "需要回答本项问题或制作请求的成果", "task": question, "need": "project", "output": "report", "operation": "preview", "analysis_from_conversation": True,
    }]}), AIMessage(content="waiting for validated plan")])
    cfg = config()
    cfg.database.backend = "sqlite"
    cfg.subagents.approvals.enabled = True
    monkeypatch.setenv("AGENT_BASE_DB_PATH", str(tmp_path / "child.db"))
    store = ApprovalStore(ndt.sf, owner=ndt.owner, project_id=ndt.project_id, thread_id=ndt.thread_id, run_id="iae-report-run")
    control = ApprovalRuntime(store, config={"context": {"project_id": ndt.project_id, "thread_id": ndt.thread_id,
        "ndt_auto_approve_tools": True}}, app_config=cfg)
    reviewer = CaptureModel(responses=[approval_review("return_to_lead")])
    control.lead_model = reviewer
    control.review_operations = ndt
    await control.initialize()
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, writer, approval_runtime=control)
    approvals = ApprovalMiddleware(control)
    run_config = {"configurable": {"thread_id": ndt.thread_id}, "recursion_limit": 64}
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "parent.db")) as saver:
        graph = create_agent(lead, tools=[ndt.tool(allowed_operations={"delegate", "plan"})], middleware=[approvals,
            agent.FormalDraftDelegationMiddleware(operations=ndt, mode="analysis", project_intake=True, approval_middleware=approvals),
        ], checkpointer=saver)
        result = await graph.ainvoke({"messages": [HumanMessage(content=question)]}, run_config)
        if publication_forbidden:
            assert not result.get("__interrupt__") and not writer.captured and not await store.list()
            assert "已发布分析结果" in result["messages"][-1].text
            assert [row.published_result_id for row in await ndt.datasets.projects.list_published_results(ndt.project_id)] == [unrelated_id]
            return
        if not already_published:
            assert result.get("__interrupt__") and not writer.captured
            assert [row.published_result_id for row in await ndt.datasets.projects.list_published_results(ndt.project_id)] == [unrelated_id]
            approval, = await store.list()
            proposal = approval["proposal"]
            assert approval["state"] == "pending" and approval["decision"] is None and approval["grant"] is None
            assert proposal["operation"] == "result_publish" and {"operation": "result_publish", **proposal["arguments"]} == publish_action
            assert proposal["binding"]["report_source"] == {
                "analysis_id": finished_iae, "result_id": result_id, "output_sha256": receipt["data"]["output_sha256"],
            }
            card = public_approval(approval)
            assert [option["id"] for option in card["options"]] == ["once", "adjust", "stop"]
            assert "当前项目" in card["summary"] and "报告草稿" in card["summary"]
            binding = proposal["binding"]
            changed_arguments = {**proposal["arguments"], "idempotency_key": "different-authorization"}
            out_of_scope = {**proposal, "arguments": changed_arguments, "arguments_hash": canonical_json_hash(changed_arguments)}
            expected_scope = {key: binding[key] for key in ("phase_id", "owner", "thread_id", "project_id", "operation", "policy_hash")}
            with pytest.raises(ApprovalConflict, match="参数超出"):
                await review_child_request(control, control.state["children"][approval["phase_id"]], out_of_scope,
                                           expected_scope=expected_scope)
            # This fixture resumes a legacy run, with a current authenticated
            # owner but no newly issued task-policy metadata.
            identity_reader = AsyncMock(return_value=SimpleNamespace(id=ndt.owner, token_version=0))
            monkeypatch.setattr("app.gateway.deps.get_local_provider", lambda: SimpleNamespace(get_user=identity_reader))
            record = SimpleNamespace(thread_id=ndt.thread_id, run_id=store.run_id, user_id=store.owner, metadata={})
            await approval_service.validate_pending_proposal(record, store,
                approval["approval_id"], SimpleNamespace(app_config=cfg))
            identity_reader.assert_awaited_once_with(ndt.owner)
            decided = await store.decide(approval["approval_id"], revision=approval["revision"], option_id="once",
                                         idempotency_key="confirm-result")
            assert decided["decision"]["option_id"] == "once" and decided["grant"]["invocation_id"] == proposal["invocation_id"]
            await control.refresh()
            result = await graph.ainvoke(await checkpoint_resume_input(graph, run_config), run_config)

    assert not reviewer.captured
    assert not result.get("__interrupt__"), await store.list()
    plan, = [call["args"]["action"] for msg in result["messages"] for call in getattr(msg, "tool_calls", [])
             if call["args"].get("action", {}).get("operation") == "plan"]
    nodes = plan["nodes"]
    assert [node["required_operations"] for node in nodes] == (
        [["published_results"]] if already_published else [["result_publish"], ["published_results"]])
    assert nodes[-1]["depends_on"] == ([] if already_published else [nodes[0]["node_id"]])
    assert len(writer.captured) == 2, result["messages"][-1].text
    published, = [row for row in await ndt.datasets.projects.list_published_results(ndt.project_id) if row.source_result_id == result_id]
    if not already_published:
        publish_receipt = await store.receipt(proposal["invocation_id"])
        assert publish_receipt["state"] == "completed"
        tool_result = json.loads(publish_receipt["response"]["content"])
        assert tool_result["state"] == "succeeded" and tool_result["data"]["published_result_id"] == published.published_result_id
    assert len(await store.list()) == (0 if already_published else 1)
    final = result["messages"][-1]
    bound = re.search(r'preview="([a-f0-9]{32})"', final.text)
    assert body in final.text and bound, final.text
    preview = await NdtRepository(ndt.sf).get_document_preview(ndt.owner, ndt.project_id, ndt.thread_id, bound[1])
    assert preview.saved_json is None and preview.references_json["published_result_ids"] == [published.published_result_id]
    audit = await ndt.trace()
    assert sum(row["operation"] == "result_publish" and row["state"] == "succeeded" for row in audit) == 1


def test_unexpected_write_receipt_keeps_original_delivery_gate(ndt):
    async def exercise():
        rejected = await ndt.execute(create())
        ndt.preview_only = True
        response = await receipt(ndt, [rejected])
        response["answer"] = PREVIEW
        reviewed = await ndt.review_report_delivery(response)
        assert reviewed["report_delivery"]["write_attempted"] is True
        assert reviewed["report_delivery"]["status"] == "needs_revision"
        assert reviewed["answer"] != PREVIEW
    asyncio.run(exercise())


def test_fixed_report_worker_can_emit_outline_after_old_draft_reads_without_writes(ndt, monkeypatch):
    saved = asyncio.run(ndt.datasets.projects.create_deliverable(ndt.project_id,
        NdtDeliverableCreateRequest(kind="report", title="Existing draft", content="No published result"), idempotency_key="old"))
    ndt.preview_only = True
    model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "read_draft", "id": "read", "args": {"deliverable_id": saved.deliverable_id}}]), AIMessage(content=PREVIEW)])
    delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=public_tools(), web_search_enabled=True)
    result = asyncio.run(delegate("ndt-report-writer", "Generate an unsaved empty report outline"))
    assert result["answer"] == PREVIEW and "report_delivery" not in result
    assert result["report_source_observations"]["status"] == "needs_revision"
    assert len(model.captured) == 2 and not {"web_search", "web_fetch"} & set(model.bound_names)
    with pytest.raises(PermissionError):
        asyncio.run(delegate("temporary", "write", role="writer"))
    trace = asyncio.run(ndt.trace())
    assert not any(row["operation"] in {"draft_create", "draft_update", "result_publish"} for row in trace)


@pytest.mark.parametrize("reference,accepted,bind_preview", [
    ("real-tool-call", True, False), ("durable-action-id", False, False), ("real-tool-call", True, True),
])
def test_lead_receives_exact_eligible_call_ids_without_accepting_action_id_aliases(ndt, reference, accepted, bind_preview):
    from test_ndt_auto_delegation import record_handoffs

    async def exercise():
        ndt.preview_only = True
        messages = [HumanMessage(content="仅生成正文预览"), AIMessage(content="", tool_calls=[{
            "name": "ndt_action", "id": "real-tool-call", "args": {"action": {
                "operation": "delegate", "expert": "ndt-report-writer", "task": "仅生成正文预览", "user_goal_ids": ["g1"]}}}]),
            ToolMessage(name="ndt_action", tool_call_id="real-tool-call", content=json.dumps({
                "action_id": "durable-action-id", "state": "succeeded", "data": {
                    "execution_status": "completed", "answer": PREVIEW,
                    **({"expert": "ndt-report-writer", "preview_sources": {}} if bind_preview else {}),
                    "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1", "actions": [],
                        **({"delegation_id": "verified-report-delegation"} if bind_preview else {})}}}))]
        handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="", tool_calls=[{
            "name": "ndt_delivery", "id": "delivery", "args": {
                "kind": "formal_document", "source_call_ids": [reference], "answer": PREVIEW}}])]))
        middleware = agent.FormalDraftDelegationMiddleware(operations=ndt, mode="report")
        await record_handoffs(middleware, messages)
        result = await middleware.awrap_model_call(
            ModelRequest(model=None, messages=messages, tools=[ndt.tool(allowed_operations={"delegate", "plan"})]), handler)
        contract = handler.call_args.args[0].messages[-1].text
        assert '"formal_document": ["real-tool-call"]' in contract and '"professional": ["real-tool-call"]' in contract
        assert "不能填写工具返回的 action_id" in contract
        assert "durable-action-id" not in contract
        if accepted:
            answer = result.result[-1].content
            if bind_preview:
                bound = re.search(r'preview="([a-f0-9]{32})"', answer)
                assert bound and answer.replace(f" {bound[0]}", "") == PREVIEW
                persisted = await ndt.datasets.projects.get_document_preview(ndt.project_id, ndt.thread_id, bound[1])
                assert persisted.preview_id == bound[1] and persisted.saved is None
            else:
                assert answer == PREVIEW
            assert result.result[-1].additional_kwargs["ndt_delivery"]["source_call_ids"] == [reference]
        else:
            assert result.result[-1].additional_kwargs["delegation_delivery_gated"]
            assert "交付引用尚未通过核验" in result.result[-1].content
            assert "启用子智能体" not in result.result[-1].content
    asyncio.run(exercise())


def test_preview_stage_requires_real_body_and_normal_stage_schema_is_unchanged():
    values = {"outcome": "complete", "summary": "交接说明", "remaining": []}
    assert "document_body" not in StageProgress.model_fields
    assert StageProgress.model_validate(values).outcome == "complete"
    for body in (None, "", "  \n"):
        with pytest.raises(ValidationError):
            PreviewStageProgress.model_validate({**values, **({"document_body": body} if body is not None else {})})
    with pytest.raises(ValidationError):
        PreviewStageProgress.model_validate({**values, "document_body": "x" * 15001})
    assert PreviewStageProgress.model_validate({**values, "outcome": "blocked", "document_body": ""}).document_body == ""
    body = "\n# 报告\n\n  保留行尾空格。  \n"
    assert PreviewStageProgress.model_validate({**values, "document_body": body}).document_body == body


@pytest.mark.parametrize("role,preview,marker,uses_preview", [
    ("ndt-report-writer", True, True, True),
    ("ndt-report-writer", False, True, False),
    ("ndt-report-writer", True, False, False),
    ("ndt-quality-reviewer", True, True, False),
])
def test_preview_stage_schema_is_bound_to_server_scope_and_report_writer(ndt, tmp_path, role, preview, marker, uses_preview):
    async def exercise():
        engine, _, control = await setup(tmp_path)
        try:
            scoped = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id,
                              expert_role=role, preview_only=preview)
            child = await control.child(key="schema", assignment="report preview", tools=[], operations=scoped)
            child.info.update(require_stage_report=True, document_preview=marker)
            tool = ApprovalMiddleware(control, child=child).tools[0]
            assert (tool.args_schema is PreviewStageProgress) is uses_preview
            if not uses_preview:
                assert ("document_body" in tool.args_schema.model_fields) is (role in {"ndt-plan-engineer", "ndt-report-writer"})
        finally:
            await engine.dispose()
    asyncio.run(exercise())


@pytest.mark.parametrize("role,kind,preview", [("ndt-report-writer", "report", True), ("ndt-plan-engineer", "plan", False)])
def test_stage_early_termination_returns_actual_preview_body_outside_summary(ndt, tmp_path, role, kind, preview):
    async def exercise():
        engine, store, control = await setup(tmp_path)
        try:
            scoped = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id,
                              expert_role=role, preview_only=preview)
            child = await control.child(key="preview", assignment="report preview", tools=[], operations=scoped)
            child.info.update(require_stage_report=True, document_preview=True)
            middleware = ApprovalMiddleware(control, child=child)
            body = "# 检测报告\n\n## 检测结果\n待补充。\n"
            model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "stage_progress", "id": "stage", "args": {
                "outcome": "complete", "summary": "仅为未保存预览，来源缺项需后续补充。", "remaining": [], "document_body": body}}]),
                AIMessage(content="must not call the model again")])
            graph = create_agent(model=model, tools=middleware.tools, middleware=[middleware])
            result = await graph.ainvoke({"messages": [HumanMessage(content="生成未保存正文预览")]})
            answer = result["messages"][-1].content
            assert answer == f':::ndt-document{{kind="{kind}"}}\n' + body + ":::\n\n仅为未保存预览，来源缺项需后续补充。"
            assert child.info["stage_report"]["document_body"] == body
            assert child.info["stage_report"]["summary"] == "仅为未保存预览，来源缺项需后续补充。"
            assert len(model.captured) == 1
            assert await store.list() == []
        finally:
            await engine.dispose()
    asyncio.run(exercise())
