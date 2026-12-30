"""Native web workers share research limits and scoped in-flight fetches."""

import asyncio
import json
import re
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.research import ResearchRun
from app.ndt.roles import EXPERT_OPERATIONS_BY_ROLE
from app.ndt.web_access import LeadWebAccess
from deerflow.config.subagents_config import ResearchBudgetConfig
from deerflow.tools.mcp_metadata import tag_mcp_tool

URL = "https://example.com/"


def test_missing_role_skill_blocks_one_dispatch_and_healthy_role_still_runs(ndt, monkeypatch):
    from types import SimpleNamespace
    from app.ndt import experts

    storage = experts.get_or_new_skill_storage

    def without_report_skill(**kwargs):
        skills = [s for s in storage(**kwargs).load_skills() if s.name != "ndt-report-writing"]
        return SimpleNamespace(load_skills=lambda: skills)

    monkeypatch.setattr(experts, "get_or_new_skill_storage", without_report_skill)
    model = CaptureModel(responses=[AIMessage(content="Data handoff")])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model)
    assert set(ndt.delegate.unavailable_experts) == {"ndt-report-writer"}
    blocked = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-report-writer", "task": "Prepare the draft"}))
    assert blocked["state"] == "blocked" and blocked["error_code"] == "expert_skill_unavailable"
    assert "ndt-report-writing" in blocked["data"]["message"] and not model.captured
    ready = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-data-analyst", "task": "Return the available data"}))
    assert ready["state"] == "succeeded" and len(model.captured) == 1


@pytest.mark.parametrize("explicit,mcp", [(False, False), (True, False), (True, True)])
def test_worker_web_limits_match_the_research_ledger_without_relaxing_mcp(ndt, monkeypatch, explicit, mcp):
    searches, fetches, configurations = [], [], []

    def search(query: str):
        searches.append(query)
        return {"results": [{"title": "Public source", "url": URL + str(i)} for i in range(4)]}

    def fetch(url: str):
        fetches.append(url)
        return {"status": "ok", "content": "This public source describes its own example."}

    tools = [StructuredTool.from_function(search, name="web_search", description="Search public pages"),
             StructuredTool.from_function(fetch, name="web_fetch", description="Read public pages")]
    if mcp:
        tools = [tag_mcp_tool(tool) for tool in tools]
    model = CaptureModel(responses=[
        *[AIMessage(content="", tool_calls=[{"name": "web_search", "id": f"q{i}", "args": {"query": f"public topic {i}"}}]) for i in range(3)],
        *[AIMessage(content="", tool_calls=[{"name": "web_fetch", "id": f"f{i}", "args": {"url": URL + str(i)}}]) for i in range(4)],
        AIMessage(content="", tool_calls=[{"name": "research_progress", "id": "handoff", "args": {
            "outcome": "blocked", "summary": "Sources read; the requested fact is not established.", "gaps": ["Requested fact remains unverified."]}}]),
        AIMessage(content="Requested fact remains unverified."),
    ])
    delegate, executor_module = real_delegate(ndt, monkeypatch, model, integrations=tools, web_search_enabled=True)
    original_init = executor_module.SubagentExecutor.__init__

    def capture_config(worker, *args, **kwargs):
        configurations.append(dict(kwargs["app_config"].subagents.tool_call_limits))
        original_init(worker, *args, **kwargs)

    monkeypatch.setattr(executor_module.SubagentExecutor, "__init__", capture_config)
    response = asyncio.run(delegate("ndt-policy-expert", "Check three independent public topics and four source pages.",
                                   **({"allow_web": True} if explicit else {})))
    assert len(searches) == (2 if mcp else 3)
    assert len(fetches) == (3 if mcp else 4)
    assert response["web_tool_limits"] == {"web_search": 6, "web_fetch": 8}
    assert configurations == ([{"web_search": 2, "web_fetch": 3, "web_extract": 1}] if mcp else [{"web_extract": 1}])
    blocked = any("Hard limit" in str(message.content) for batch in model.captured for message in batch if isinstance(message, ToolMessage))
    assert blocked is mcp
    if mcp:
        assert response["budget_handoff"]["limits"] == {"web_search": 2, "web_fetch": 3}


@pytest.mark.parametrize("different_options,refresh,expected", [(False, False, 1), (True, False, 2), (False, True, 2)])
def test_parallel_lazy_fetches_share_only_identical_non_refresh_calls(different_options, refresh, expected):
    async def run():
        calls = []

        async def fetch(url: str, format: str = "text"):
            calls.append((url, format))
            await asyncio.sleep(0.02)
            return {"status": "ok", "content": "Example source body in " + format}

        source = StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="Read a public page")
        ledger = ResearchRun(ResearchBudgetConfig())
        access = LeadWebAccess([source], ledger, owner="owner", thread_id="thread", project_id="", assignment=URL)
        fetch_tool = access.tools[0]
        assert "refresh" in fetch_tool.args_schema.model_fields
        responses = await asyncio.gather(fetch_tool.ainvoke({"url": URL, "format": "text", "refresh": refresh}),
            fetch_tool.ainvoke({"url": URL, "format": "markdown" if different_options else "text", "refresh": refresh}))
        assert len(calls) == ledger.used["web_fetch"] == expected
        assert all(json.loads(response)["status"] == "ok" for response in responses)
        if expected == 1:
            assert json.loads(responses[0])["evidence_id"] == json.loads(responses[1])["evidence_id"]
        assert "Fetch blocked:" in await access.call("web_fetch", {"url": "https://example.net/unassigned"})
        assert len(calls) == ledger.used["web_fetch"] == expected
        access.batch.close()

    asyncio.run(run())


def test_lazy_fetch_scope_isolated_and_renewal_keeps_request_budget():
    async def run():
        calls = []

        async def fetch(url: str):
            calls.append(url)
            await asyncio.sleep(0.02)
            return {"status": "ok", "content": "Example public source body."}

        source = StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="Read a public page")
        ledger = ResearchRun(ResearchBudgetConfig(max_fetches=3, fetch_cache_ttl_seconds=0))
        first = LeadWebAccess([source], ledger, owner="owner", thread_id="first", project_id="", assignment=URL)
        second = LeadWebAccess([source], ledger, owner="owner", thread_id="second", project_id="", assignment=URL)
        # Release unused reservations before starting the independent scope.
        await first.call("web_fetch", {"url": URL})
        await first.progress(outcome="blocked", summary="Need another fact.", gaps=["Fact not established."])
        await second.call("web_fetch", {"url": URL})
        await second.progress(outcome="blocked", summary="Need another fact.", gaps=["Fact not established."])
        await first.call("web_fetch", {"url": URL})
        assert first.batch.task.batches == 2
        assert len(ledger.tasks) == 2 and len(calls) == ledger.used["web_fetch"] == 3
        await first.progress(outcome="blocked", summary="Still unverified.", gaps=["Fact not established."])
        denied = json.loads(await first.call("web_fetch", {"url": URL}))
        assert denied["status"] == "blocked" and len(calls) == 3

    asyncio.run(run())


@pytest.mark.asyncio
async def test_automatic_web_approval_restart_preserves_renewed_batch_and_evidence(tmp_path):
    from test_ndt_phase_approvals import setup

    from app.ndt.approvals import ApprovalRuntime

    urls = [URL + "first", URL + "second"]
    assignment = "Read these public sources: " + " ".join(urls)
    calls = []

    def fetch(url: str):
        calls.append(url)
        return {"status": "ok", "content": "Example public source body for " + url}

    tool = StructuredTool.from_function(fetch, name="web_fetch", description="Read a public source")
    engine, store, control = await setup(tmp_path)

    async def attach(runtime):
        child = await runtime.child(key="automatic-restart", assignment=assignment, tools=["web_fetch"])
        access = LeadWebAccess([tool], runtime.research, owner=store.owner, thread_id=store.thread_id, project_id="",
            approval_runtime=runtime, actor="expert:" + child.phase_id, state=child.info, assignment=assignment, worker=True,
            on_batch=lambda batch: setattr(child, "batch", batch))
        child.web_session = access
        if child.restoring:
            access.restore_saved_batch()
        return child, access

    async def restart():
        saved = await store.snapshot()
        runtime = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
        runtime.research = ResearchRun.restore(control.research.config, saved["runtime"]["research"])
        await runtime.initialize()
        return runtime

    try:
        control.research = ResearchRun(control.app_config.subagents.research)
        child, access = await attach(control)
        first = json.loads(await access.call("web_fetch", {"url": urls[0]}))
        assert first["status"] == "ok"
        access.progress_requested = True
        child.batch.prepare_handoff(phase_ending=True)
        await child.hit_execution_limit("graph_checkpoint")
        row = control.pending()[0]
        child.batch.close()
        await access._persist()
        await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="resume-auto")

        resumed = await restart()
        child, access = await attach(resumed)
        assert child.batch.closed and child.batch.handoff_only and access.progress_requested
        approved = await store.get(row["approval_id"])
        assert await resumed.apply_stage(approved, "phase", child)
        assert await resumed.apply_stage(approved, "phase", child)
        assert child.info["stage"] == child.batch.task.batches == 2
        saved = (await store.snapshot())["runtime"]["children"][child.phase_id]
        assert "auto_web_batch" not in saved
        assert not any(saved["batch"][key] for key in ("closed", "handoff_only", "progress_requested"))

        resumed_again = await restart()
        child, access = await attach(resumed_again)
        assert child.info["stage"] == child.batch.task.batches == 2
        second = json.loads(await access.call("web_fetch", {"url": urls[1]}))
        assert second["status"] == "ok" and first["evidence_id"] in child.batch.task.evidence
        assert calls == urls and resumed_again.research.used["web_fetch"] == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_execution_limit_with_a_confirmed_blocker_creates_no_resume_marker(tmp_path):
    from test_ndt_phase_approvals import setup

    engine, store, control = await setup(tmp_path)
    try:
        child = await control.child(key="hard-blocker", assignment="Read current standard", tools=["read_public_standard"])
        child.info["permission_denials"] = {"old": {"operation": "read_public_standard", "error_code": "permission_denied"}}
        await child.hit_execution_limit("phase_time")
        saved = (await store.snapshot())["runtime"]["children"][child.phase_id]
        assert not control.pending() and saved["status"] == "failed"
        assert saved["returned_to_lead"] and "resume_approval_id" not in saved and "resume_mode" not in saved
    finally:
        await engine.dispose()


def test_specialist_skill_instructions_match_their_effective_permissions():
    skills = Path(__file__).resolve().parents[2] / "skills" / "public"
    report = (skills / "ndt-report-writing/SKILL.md").read_text(encoding="utf-8")
    reads = report.split("按任务读取 ", 1)[1].split("。", 1)[0]
    from app.ndt.experts import expert_tool_names

    assert set(re.findall(r"\b[a-z_]+\b", reads)) <= expert_tool_names("ndt-report-writer")
    assert "再用 result" not in report and "交回主智能体委派数据专家" in report
    data = (skills / "ndt-data-validation/SKILL.md").read_text(encoding="utf-8")
    assert "analysis_delete" not in EXPERT_OPERATIONS_BY_ROLE["ndt-data-analyst"]
    assert "调用 analysis_delete" not in data and "数据专家无删除权限" in data
    standards = (skills / "ndt-standards-review/SKILL.md").read_text(encoding="utf-8")
    web = (skills / "web-research/SKILL.md").read_text(encoding="utf-8")
    assert "同一次委派" in standards and "联网搜索开关" in standards
    assert "其他非政策固定专家也只在本轮" not in web and "政策专家默认联网" not in web
    assert "关闭时包括政策专家在内均不能联网" in web
