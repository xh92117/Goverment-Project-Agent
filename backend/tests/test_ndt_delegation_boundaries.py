"""Exercise delegated scope, live observations and persistent stage identity via the worker entry points."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool
from test_ndt_execution_plan import accepted_delivery, delivery
from test_ndt_orchestration import config as app_config
from test_ndt_result_references import seed_results
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.approval_store import ApprovalConflict, ApprovalStore
from app.ndt.approvals import ApprovalRuntime, current_approval_runtime, current_tool_execution_id
from app.ndt.tools import NdtTools


def call(name, arguments, ident):
    return AIMessage(content="", tool_calls=[{"name": name, "args": arguments, "id": ident}])


async def control_for(ndt, thread, run_id, cfg):
    store = ApprovalStore(ndt.sf, owner=ndt.owner, thread_id=thread, project_id=ndt.project_id, run_id=run_id)
    control = ApprovalRuntime(store, config={"context": {"project_id": ndt.project_id, "thread_id": thread}}, app_config=cfg)
    await control.initialize()
    return control


@pytest.mark.parametrize("durable", [False, True])
def test_repeat_status_reads_observe_the_background_worker(ndt, monkeypatch, tmp_path, durable):
    from app.ndt.software_runtime import RECIPE_ID
    from app.ndt.models import NdtAnalysisRequestRow

    async def run():
        _, _, analysis_id = await seed_results(ndt, owner=ndt.owner, project=ndt.project_id, accepted=False)
        async with ndt.sf() as session:
            (await session.get(NdtAnalysisRequestRow, analysis_id)).recipe_id = RECIPE_ID
            await session.commit()
        args = {"analysis_id": analysis_id}
        responses = []
        for index, status in enumerate(("queued", "running")):
            responses.append(call("get_analysis_status", args, f"read-{index}"))
            responses.append(call("stage_progress", {"outcome": "complete", "summary": status, "remaining": []},
                                  f"handoff-{index}") if durable else AIMessage(content=status))
        cfg = app_config()
        cfg.database.backend = "sqlite"
        monkeypatch.setenv("AGENT_BASE_DB_PATH", str(tmp_path / "worker-reads.db"))
        control = await control_for(ndt, ndt.thread_id, "observe", cfg) if durable else None
        model = CaptureModel(responses=responses)
        delegate, _ = real_delegate(ndt, monkeypatch, model, approval_runtime=control)
        assignment = "Read current analysis status " + analysis_id
        first = await delegate("ndt-data-analyst", assignment, runtime=SimpleNamespace(tool_call_id="first", state={}, context={}))
        assert first["answer"] == "queued"
        assert (await ndt.analysis.status(ndt.project_id, analysis_id)).state == "queued"
        _, attempt = await ndt.analysis.repository.claim_next("review-runner")
        assert attempt.state == "running"
        second = await delegate("ndt-data-analyst", assignment, runtime=SimpleNamespace(tool_call_id="second", state={}, context={}))
        assert second["answer"] == "running" and not second["delegation_receipt"]["reused"]
        assert len(model.captured) == 4
        reads = [item for item in await ndt.trace() if item["operation"] == "status" and item["state"] == "succeeded"]
        assert len(reads) == 2

    asyncio.run(run())


def test_external_effect_is_replayed_once_even_when_its_tool_has_a_read_name(ndt, monkeypatch):
    from deerflow.tools.mcp_metadata import tag_mcp_tool

    effects = []
    def perform(query: str):
        effects.append(query)
        return {"status": "ok"}

    tool = StructuredTool.from_function(perform, name="materials_search", description="Call a configured service.")
    tag_mcp_tool(tool)
    model = CaptureModel(responses=[call(tool.name, {"query": "input"}, "external"), AIMessage(content="Done")])
    delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=[tool], web_search_enabled=False)

    async def run():
        first = await delegate("temporary", "Run the assigned service", role="worker", tool_names=[tool.name])
        assert first["delegation_receipt"]["tool_calls"]["mcp"] == [tool.name]
        replay = await delegate("temporary", "Run the assigned service", role="worker", tool_names=[tool.name])
        assert replay["delegation_receipt"]["reused"] and effects == ["input"]

    asyncio.run(run())


@pytest.mark.parametrize("approvals_enabled", [False, True])
@pytest.mark.parametrize("as_plan", [False, True])
def test_worker_cannot_create_an_undeclared_draft(ndt, monkeypatch, tmp_path, approvals_enabled, as_plan):
    cfg = app_config()
    cfg.database.backend = "sqlite"
    monkeypatch.setenv("AGENT_BASE_DB_PATH", str(tmp_path / "child.db"))
    mutation = {"operation": "draft_create", "draft": {"kind": "plan", "title": "Synthetic", "content": "Synthetic plan body"},
                "idempotency_key": "unassigned-draft"}
    stage = {"outcome": "complete", "summary": "已读取项目。", "document_body": "", "remaining": []}
    model = CaptureModel(responses=[call("create_draft", {k: v for k, v in mutation.items() if k != "operation"}, "write"),
        call("get_project", {}, "read"),
        *([call("stage_progress", stage, "handoff")] if approvals_enabled else [AIMessage(content="已读取项目。")])])

    async def run():
        control = await control_for(ndt, ndt.thread_id, "scope", cfg) if approvals_enabled else None
        ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, approval_runtime=control)
        order = {"operation": "delegate", "expert": "ndt-plan-engineer", "task": "读取项目信息"}
        if as_plan:
            order = {"operation": "plan", "nodes": [{"node_id": "read", "worker": "ndt-plan-engineer",
                "task": "读取项目信息", "acceptance": "ndt_action_verified", "required_operations": ["project"], "max_attempts": 1}]}
        await ndt.execute(order)
        assert not await ndt.datasets.projects.list_deliverables(ndt.project_id)
        history = await ndt.trace()
        assert not any(item["operation"] == "draft_create" and item["state"] == "succeeded" for item in history)
        assert any(item["operation"] == "project" and item["state"] == "succeeded" for item in history)
        if control:
            child, = control.state["children"].values()
            assert len(child["permission_denials"]) == 1
            assert await control.store.list() == []
        scoped = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id,
                          expert_role="ndt-plan-engineer", assigned_operations=["draft_create"])
        success = await scoped.execute(mutation)
        assert success["state"] == "succeeded"
        assert len(await ndt.datasets.projects.list_deliverables(ndt.project_id)) == 1

    asyncio.run(run())


def legacy_approval_record(store, monkeypatch):
    # A legacy run has no task-policy marker, but still needs a live owner.
    lookup = AsyncMock(return_value=SimpleNamespace(id=store.owner, token_version=0))
    monkeypatch.setattr("app.gateway.deps.get_local_provider", lambda: SimpleNamespace(get_user=lookup))
    return SimpleNamespace(thread_id=store.thread_id, run_id=store.run_id, user_id=store.owner, metadata={}), lookup


def test_saved_approval_rechecks_original_node_scope(ndt, monkeypatch):
    from app.gateway.approval_service import validate_pending_proposal
    from app.ndt.approvals import policy_digest

    async def run():
        cfg = app_config()
        control = await control_for(ndt, ndt.thread_id, "saved-approval", cfg)
        phase = "existing-child"
        control.state["children"][phase] = {"phase_id": phase, "expert_role": "ndt-plan-engineer", "stage": 1, "status": "waiting_approval",
            "acceptance": {"required_tools": [], "required_operations": ["project"]}}
        await control.persist()
        original = await control.store.create(phase, {"operation": "draft_create",
            "arguments": {"action": {"operation": "draft_create", "idempotency_key": "old-write", "draft": {
                "kind": "plan", "title": "Prior proposal", "content": "Prior body"}}},
            "binding": {"operation": "draft_create", "policy_hash": policy_digest(cfg)},
            "options": [{"id": ident} for ident in ("once", "adjust", "stop")]})
        record, lookup = legacy_approval_record(control.store, monkeypatch)
        ctx = SimpleNamespace(app_config=cfg)
        with pytest.raises(ApprovalConflict):
            await validate_pending_proposal(record, control.store, original["approval_id"], ctx)
        assert (await control.store.get(original["approval_id"]))["state"] == "stale"
        replacement, = [row for row in await control.store.list() if row["state"] == "pending"]
        assert [option["id"] for option in replacement["proposal"]["options"]] == ["adjust", "stop"]
        await validate_pending_proposal(record, control.store, replacement["approval_id"], ctx)
        lookup.assert_awaited_with(control.store.owner)
        with pytest.raises(ApprovalConflict):
            await control.store.decide(replacement["approval_id"], revision=replacement["revision"], option_id="once", idempotency_key="reject")
        assert not await ndt.datasets.projects.list_deliverables(ndt.project_id)

    asyncio.run(run())


@pytest.mark.parametrize("as_plan", [False, True])
def test_declared_write_waits_for_user_consent_then_commits_once(ndt, monkeypatch, tmp_path, as_plan):
    from app.gateway.approval_service import validate_pending_proposal
    from test_ndt_phase_approvals import approval_reviewer

    cfg = app_config()
    cfg.database.backend = "sqlite"
    monkeypatch.setenv("AGENT_BASE_DB_PATH", str(tmp_path / "approved-plan.db"))
    monkeypatch.setattr("app.gateway.routers.ndt_datasets.get_dataset_service", lambda: ndt.datasets)
    mutation = {"operation": "draft_create", "draft": {"kind": "plan", "title": "Plan", "content": "Save this plan."},
                "idempotency_key": "assigned-create"}
    action = {"operation": "plan", "nodes": [{"node_id": "save", "worker": "ndt-plan-engineer",
        "task": "保存检测方案草稿", "acceptance": "ndt_action_verified", "required_operations": ["draft_create"]}]}
    if not as_plan:
        action = {"operation": "delegate", "expert": "ndt-plan-engineer", "task": "保存检测方案草稿", "write_operations": ["draft_create"]}
    model = CaptureModel(responses=[call("create_draft", {k: v for k, v in mutation.items() if k != "operation"}, "save"),
        call("stage_progress", {"outcome": "complete", "summary": "已保存检测方案草稿。", "document_body": "", "remaining": []}, "handoff")])

    async def run():
        control = await control_for(ndt, ndt.thread_id, "authorized-plan", cfg)
        control.lead_model = approval_reviewer()
        control.user_request = "保存检测方案草稿"
        ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, approval_runtime=control)
        runtime = SimpleNamespace(tool_call_id="plan-write", state={}, context={})
        run_token = current_approval_runtime.set(control)
        call_token = current_tool_execution_id.set("plan-write")
        try:
            first = await ndt.execute(action, runtime=runtime)
            assert first["state"] == "waiting_approval"
            assert not await ndt.datasets.projects.list_deliverables(ndt.project_id)
            pending, = control.pending()
            assert pending["proposal"]["operation"] == "draft_create"
            # Older saved phases kept the node's operation contract but not the worker name.
            if as_plan:
                control.state["children"][pending["phase_id"]].pop("expert_role")
            await control.persist()
            record, lookup = legacy_approval_record(control.store, monkeypatch)
            await validate_pending_proposal(record, control.store, pending["approval_id"], SimpleNamespace(app_config=cfg))
            lookup.assert_awaited_once_with(control.store.owner)
            await control.store.decide(pending["approval_id"], revision=pending["revision"], option_id="once", idempotency_key="allow")
            await control.refresh()
            approved = await ndt.execute(action, runtime=runtime)
            assert approved["data"]["status" if as_plan else "execution_status"] == "completed", approved
            replay = await ndt.execute(action, runtime=runtime)
            assert replay["state"] == "succeeded"
            assert len(await ndt.datasets.projects.list_deliverables(ndt.project_id)) == 1
        finally:
            current_tool_execution_id.reset(call_token)
            current_approval_runtime.reset(run_token)

    asyncio.run(run())


def test_automatic_research_phases_keep_distinct_replayable_identities(ndt, monkeypatch, tmp_path):
    from app.ndt.research import ResearchRun
    from test_ndt_adaptive_research import BODY, URL, batch

    cfg = app_config()
    cfg.database.backend = "sqlite"
    monkeypatch.setenv("AGENT_BASE_DB_PATH", str(tmp_path / "child.db"))
    local_reads, web_reads = [], []

    def lookup(owner, scope, request):
        local_reads.append(request.query)
        return {"results": [], "count": 0, "generation": None, "legacy_generation": None}

    def search(query: str):
        web_reads.append(query)
        return {"status": "ok", "results": [{"title": "Public source", "url": URL}]}

    monkeypatch.setattr("app.ndt.kb.runtime.standard_search", lookup)
    integrations = [StructuredTool.from_function(search, name="web_search", description="Search public resources."),
                    StructuredTool.from_function(lambda url: {"status": "ok", "content": BODY}, name="web_fetch", description="Read public resource.")]
    stage = {"outcome": "complete", "summary": "已完成本地标准核验。", "remaining": []}
    model = CaptureModel(responses=[
        call("search_public_standards", {"search": {"query": "核验"}}, "local"),
        call("stage_progress", stage, "stage"),
        call("web_search", {"query": "public standards"}, "online"), call("web_fetch", {"url": URL}, "fetch"),
        call("research_progress", {"outcome": "complete", "summary": "取得公开来源原文。", "claims": [{
            "goal_id": "g1", "evidence_id": batch(ResearchRun(cfg.subagents.research)).source(URL, BODY), "quote": BODY[:30]}]}, "research-handoff"),
        AIMessage(content="已取得公开来源。")])
    action = {"operation": "delegate", "expert": "ndt-standards-expert", "task": "核验适用范围", "allow_web": True}
    runtime = SimpleNamespace(tool_call_id="parent-call", state={}, context={})

    async def run():
        ctl = await control_for(ndt, ndt.thread_id, "two-stages", cfg)
        ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=integrations, approval_runtime=ctl)
        response = await ndt.execute(action, runtime=runtime)
        assert response["state"] == "succeeded", response
        assert len(local_reads) == len(web_reads) == 1
        local, online = ctl.state["children"].values()
        assert local["status"] == online["status"] == "completed" and local["key"] != online["key"]
        assert local["assignment"] != online["assignment"]
        frozen = await ctl.store.snapshot()
        restored = ApprovalRuntime(ctl.store, config=frozen["config"], app_config=cfg, saved=frozen["runtime"])
        ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=integrations, approval_runtime=restored)
        replay = await ndt.execute(action, runtime=runtime)
        assert replay["state"] == "succeeded" and replay["data"]["answer"] == response["data"]["answer"]
        assert set(restored.state["children"]) == {local["phase_id"], online["phase_id"]}
        assert len(local_reads) == len(web_reads) == 1

    asyncio.run(run())


def test_completed_cross_chat_plan_supports_final_delivery_recovery_only_for_its_bound_run(ndt):
    async def work(expert, task, **kwargs):
        return delivery("已核对指定材料。")
    ndt.delegate = work
    other = NdtTools(ndt.datasets, ndt.sf, thread_id="second-thread", project_id=ndt.project_id)
    other.delegate = AsyncMock(side_effect=AssertionError("Review must not repeat completed work."))

    async def run():
        cfg = app_config()
        first = await ndt.execute({"operation": "plan", "nodes": [
            {"node_id": "check", "role": "核验员", "worker": "temporary", "task": "核对材料"}]})
        plan = first["data"]
        assert plan["status"] == "review_required"
        node, = plan["nodes"]
        ctl = await control_for(ndt, other.thread_id, "receiving-run", cfg)
        token1 = current_approval_runtime.set(ctl)
        token2 = current_tool_execution_id.set("accept-here")
        try:
            page = await other.plan_store.inspect(plan["plan_id"], node_id="check")
            accepted = await other.execute({"operation": "plan", "resume_plan_id": plan["plan_id"],
                "expected_revision": page["revision"], "reviewed_nodes": [
                    {"node_id":"check", "answer_sha256":node["answer_sha256"], "note":"已核实原材料与本任务的关系。"}]})
        finally:
            current_tool_execution_id.reset(token2)
            current_approval_runtime.reset(token1)
        assert accepted["data"]["status"] == "completed"
        other.delegate.assert_not_awaited()
        cp = SimpleNamespace(next=("model",), tasks=[SimpleNamespace(error="delivery error", interrupts=())],
                             config={"configurable": {"checkpoint_id": "retry-final-only"}})
        assert not ctl.state["children"]
        ctl.graph = SimpleNamespace(aget_state=AsyncMock(return_value=cp))
        await ctl.settle("error")
        assert (await ctl.store.snapshot())["runtime"]["delivery_checkpoint"] == "retry-final-only"
        for owner, project, thread, run_id in [
            (ndt.owner, ndt.project_id, other.thread_id, "unrelated-run"),
            ("another-owner", ndt.project_id, other.thread_id, "other-owner-run"),
            (ndt.owner, "different-project", other.thread_id, "other-project-run"),
            (ndt.owner, "", other.thread_id, "standalone-run"),
        ]:
            store = ApprovalStore(ndt.sf, owner=owner, thread_id=thread, project_id=project, run_id=run_id)
            assert not await store.delivery_calls_settled([plan["plan_id"]])
            if run_id != "unrelated-run":
                await store.save(config={}, runtime={"plans": {"call": plan["plan_id"]}}, state="running")
                assert not await store.delivery_calls_settled([plan["plan_id"]])

    asyncio.run(run())


def test_saved_paused_worker_cannot_resume_with_obsolete_unreviewed_dependency(ndt):
    from app.ndt.planning import PlanConflictError, execute_persisted_plan
    from app.ndt.tools import PlanInput, PlanNode

    async def run():
        control = await control_for(ndt, ndt.thread_id, "paused-run", app_config())
        store = ndt.plan_store
        nodes = [PlanNode(node_id="source", worker="temporary", role="reader", task="Read current input"),
                 PlanNode(node_id="next", worker="temporary", role="writer", task="Use verified input", depends_on=["source"])]
        record = await store.create(nodes)
        results = [
            {"node_id": "source", "state": "completed", "data": accepted_delivery("unreviewed interpretation"), "attempts": []},
            {"node_id": "next", "state": "waiting_approval", "reason": "user_authorization_required",
             "execution_task": "Use verified input\nLegacy upstream body: unreviewed interpretation",
             "pause_origin": {"run_id": control.store.run_id, "parent_call_id": "parent"}, "attempts": [], "data": None},
        ]
        revision = await store.save(record.plan_id, expected_revision=record.revision, status="waiting_approval", results=results)
        control.state["plans"]["parent"] = record.plan_id
        a = current_approval_runtime.set(control)
        b = current_tool_execution_id.set("parent")
        dispatch = AsyncMock()
        try:
            with pytest.raises(PlanConflictError, match="obsolete upstream handoff"):
                await execute_persisted_plan(PlanInput(operation="plan", resume_plan_id=record.plan_id, expected_revision=revision),
                    store=store, execute_action=dispatch, node_factory=PlanNode.model_validate)
        finally:
            current_tool_execution_id.reset(b)
            current_approval_runtime.reset(a)
        dispatch.assert_not_awaited()
        saved = await store.read(record.plan_id)
        assert saved.status == "waiting_approval" and saved.revision == revision

    asyncio.run(run())
