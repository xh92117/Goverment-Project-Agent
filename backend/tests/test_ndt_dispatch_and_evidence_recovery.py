import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx
import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from test_ndt_agent_review import local_web, tool_call
from test_ndt_execution_plan import accepted_delivery
from test_ndt_goal_contract import dispatch, review, route
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.integrations import _readable_web_content, search_scoped_web_tools
from app.ndt.research import ResearchRun
from deerflow.config.subagents_config import ResearchBudgetConfig

URL = "https://example.org/bulletin"
BODY = "The registration desk accepts submissions."


def begin(run, actor="reader", project="project", limit=3):
    return run.begin(research_id=None, binding=("owner", "thread", project, actor), goals=["Verify the notice"],
                     assignment=URL, limits={"web_fetch": limit})


def claim(evidence_id, quote):
    return {"outcome": "complete", "summary": "Verified notice", "claims": [
        {"goal_id": "g1", "evidence_id": evidence_id, "quote": quote}]}


def test_withdrawal_invalidates_review_pending_claim_and_restored_cache():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        reviewed, pending, peer = [begin(run, actor) for actor in ("reviewed", "pending", "peer")]
        unrelated = begin(run, project="other")
        other_id = unrelated.source(URL, BODY)
        verdict = {"claim_index": 0, "verdict": "supported", "statement": BODY, "source_kind": "document",
                   "support_level": "body", "reason": "The notice explicitly gives the current status."}

        def reviews(batch):
            return {"reviews": [{"research_id": batch.task.research_id, "batch": 1, "decisions": [verdict]}]}

        for batch in (reviewed, pending):
            eid = batch.source(URL, BODY)
            assert (await batch.progress_tool().ainvoke(claim(eid, BODY)))["status"] == "recorded"
            batch.close()
        assert (await run.review_tool().ainvoke(reviews(reviewed)))["status"] == "recorded"
        assert run.delivery_evidence()[0]["supported"]

        async def gone(url: str):
            response = httpx.Response(410, request=httpx.Request("GET", url))
            response.raise_for_status()

        reader = StructuredTool.from_function(coroutine=gone, name="web_fetch", description="Read the origin")
        result = json.loads(await search_scoped_web_tools([reader], task=URL, research=peer)[0].ainvoke({"url": URL}))
        assert result["code"] == "source_withdrawn"
        assert not run.delivery_evidence()[0]["supported"]
        assert run.pending_reviews()[0]["claims"][0]["status"] == "source_withdrawn"
        assert (await run.review_tool().ainvoke(reviews(pending)))["status"] == "rejected"
        assert not reviewed.source_handoff()["sources"]
        assert unrelated.task.cached_source(URL, {})["evidence_id"] == other_id

        restored = ResearchRun.restore(run.config, run.export_state())
        old_task = restored.tasks[reviewed.task.research_id]
        assert old_task.cached_source(URL, {}) is None and eid in old_task.evidence
        resumed = restored.begin(research_id=old_task.research_id, binding=old_task.binding,
                                 assignment=URL, goals=[], limits={"web_fetch": 3})
        rejected = await resumed.progress_tool().ainvoke(claim(eid, BODY))
        assert rejected["invalid_claims"][0]["reason"] == "source_withdrawn"
        fresh_id = resumed.source(URL, BODY)
        assert (await resumed.progress_tool().ainvoke(claim(fresh_id, BODY)))["status"] == "recorded"
    asyncio.run(exercise())


def test_late_read_cannot_resurrect_a_withdrawn_source_or_authorize_its_links():
    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()
        async def fetch(url: str):
            if entered.is_set():
                return {"status": "failed", "status_code": 410}
            entered.set()
            await release.wait()
            return {"status": "ok", "content": BODY + " https://example.org/old-link"}

        run = ResearchRun(ResearchBudgetConfig())
        batch = begin(run)
        provider = StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="Read a notice")
        reader = search_scoped_web_tools([provider], task=URL, research=batch)[0]
        slow = asyncio.create_task(reader.ainvoke({"url": URL}))
        await entered.wait()
        try:
            assert json.loads(await reader.ainvoke({"url": URL, "refresh": True}))["code"] == "source_withdrawn"
        finally:
            release.set()
        assert json.loads(await slow)["code"] == "source_withdrawn"
        assert not batch.task.evidence and "https://example.org/old-link" not in batch.task.approved_urls
    asyncio.run(exercise())


def test_legacy_checkpoint_with_observed_withdrawal():
    run = ResearchRun(ResearchBudgetConfig())
    batch = begin(run)
    batch.source(URL, BODY)
    saved = run.export_state()
    task = saved["tasks"][batch.task.research_id]
    task.pop("withdrawals", None)
    task["fetches"] = [{"url": URL, "status": "completed"},
                       {"url": URL, "status": "failed", "reported_error": "Error: HTTP 410 Gone."}]
    restored = ResearchRun.restore(run.config, saved)
    assert restored.tasks[batch.task.research_id].cached_source(URL, {}) is None


def test_native_reader_preserves_origin_withdrawal_after_provider_failure(monkeypatch):
    from deerflow.community.jina_ai import tools as reader

    def origin(url, **kwargs):
        httpx.Response(410, request=httpx.Request("GET", url)).raise_for_status()

    monkeypatch.setattr(reader, "_fetch_direct_page", origin)
    result = asyncio.run(reader.web_fetch_tool.ainvoke({"url": URL, "max_chars": 2000}))
    assert result.startswith("Error:") and "HTTP 410" in result


def test_retired_reader_endpoint_does_not_withdraw_the_origin():
    async def exercise():
        batch = begin(ResearchRun(ResearchBudgetConfig()))
        eid = batch.source(URL, BODY)
        async def unavailable(url: str):
            httpx.Response(410, request=httpx.Request("GET", "https://reader.example.org/v1")).raise_for_status()
        provider = StructuredTool.from_function(coroutine=unavailable, name="web_fetch", description="Read via provider")
        reader = search_scoped_web_tools([provider], task=URL, research=batch)[0]
        with pytest.raises(httpx.HTTPStatusError):
            await reader.ainvoke({"url": URL, "refresh": True})
        assert batch.task.cached_source(URL, {})["evidence_id"] == eid
    asyncio.run(exercise())


def test_repairing_one_independent_order_executes_each_goal_once_and_finishes():
    goals = ["统计甲组试块的送检件数", "列出乙组登记表缺失的字段"]
    answers = ["甲组 6 件。", "乙组缺采样日期。"]
    calls = []
    async def worker(action: dict):
        goal_id, = action["user_goal_ids"]
        calls.append((goal_id, action["task"]))
        return {"state": "succeeded", "data": accepted_delivery(dict(zip(("g1", "g2"), answers))[goal_id])}

    proposed = AIMessage(content="", tool_calls=[dispatch(goals[0], "g1", "first"), dispatch(goals[1], "g9", "bad")])
    repair = AIMessage(content="", tool_calls=[dispatch(goals[0], "g1", "duplicate"),
        dispatch("指出乙组登记表里没有填写的栏目", "g2", "fixed")])
    final = review({"goal_id": "g1", "answer": answers[0], "source_call_ids": ["first"]},
                   {"goal_id": "g2", "answer": answers[1], "source_call_ids": ["fixed"]})
    model = CaptureModel(responses=[route(*goals), proposed, repair, final])
    tool = StructuredTool.from_function(coroutine=worker, name="ndt_action", description="Process a work order")
    graph = create_agent(model, tools=[tool], middleware=[FormalDraftDelegationMiddleware()])
    messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="；".join(goals))]}))["messages"]
    assert calls == list(zip(("g1", "g2"), goals))
    accepted, = [m for m in messages if getattr(m, "additional_kwargs", {}).get("ndt_dispatch_feedback")]
    assert [call["id"] for call in accepted.tool_calls] == ["first"]
    assert all(answer in messages[-1].text for answer in answers)


def test_missing_web_skill_allows_local_operations_and_reports_web_failure(ndt, monkeypatch):
    from app.ndt import experts

    inventory = experts.available_expert_skills
    monkeypatch.setattr(experts, "available_expert_skills", lambda config: {
        name: skill for name, skill in inventory(config).items() if name != "web-research"})
    model = CaptureModel(responses=[tool_call("ndt_action", {"action": {"operation": "project"}}, "read"),
                                    AIMessage(content="已核对项目登记。")])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=local_web())
    async def exercise():
        assert not ndt.delegate.unavailable_experts
        assert not {"web_search", "web_fetch"}.intersection(ndt.delegate.available_tools)
        response = await ndt.execute({"operation": "delegate", "expert": "ndt-data-analyst", "task": "核对项目登记"})
        assert response["state"] == "succeeded" and model.captured
        size = len(model.captured)
        unavailable = await ndt.execute({"operation": "delegate", "expert": "ndt-policy-expert",
                                         "task": "查询公开公告", "allow_web": True})
        assert unavailable["state"] != "succeeded" and "web-research" in str(unavailable)
        assert len(model.captured) == size
    asyncio.run(exercise())


def test_returned_capacity_is_shared_without_exceeding_either_limit():
    run = ResearchRun(ResearchBudgetConfig(max_fetches=3))
    holder = begin(run, limit=3)
    peers = [begin(run, actor, limit=2) for actor in ("left", "right")]
    assert all(batch.take("web_fetch") == "batch_budget_exhausted" for batch in peers)
    holder.close()
    gate = Barrier(2)
    def read(batch):
        gate.wait()
        successes = 0
        for _ in range(3):
            if batch.take("web_fetch") is None:
                successes += 1
                batch.finish_call()
        batch.close()
        return successes
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(read, peers)) == [1, 2]
    assert run.used["web_fetch"] == 3 and run.reserved["web_fetch"] == 0


def test_restore_reclaims_only_the_unused_portion_of_the_original_batch():
    run = ResearchRun(ResearchBudgetConfig(max_fetches=3))
    batch = begin(run, limit=2)
    assert batch.take("web_fetch") is None
    batch.finish_call()
    restored = ResearchRun.restore(run.config, run.export_state())
    holder = begin(restored, "peer", limit=2)
    resumed = restored.restore_batch(batch.export_state())
    assert resumed.remaining["web_fetch"] == 0
    holder.close()
    assert resumed.take("web_fetch") is None
    resumed.finish_call()
    assert resumed.take("web_fetch") == "batch_budget_exhausted"
    assert restored.used["web_fetch"] == 2 and restored.reserved["web_fetch"] == 0


@pytest.mark.parametrize("body,quote,truncated,allowed", [
    ("# 公告\n\n停止登记。", "停止登记。", False, True),
    ("仅周一至周五可以登记。", "登记。", False, False),
    ("停止登记。", "停止登记。", True, False),
    ("# 公告\n\n## 仅限西区\n停止登记。", "停止登记。", False, False),
])
def test_only_a_complete_short_body_can_use_a_short_quote(body, quote, truncated, allowed):
    batch = begin(ResearchRun(ResearchBudgetConfig()))
    eid = batch.source(URL, body, truncated=truncated)
    result = asyncio.run(batch.progress_tool().ainvoke(claim(eid, quote)))
    if isinstance(result, str):
        result = json.loads(result)
    assert (result["status"] == "recorded") is allowed


@pytest.mark.parametrize("body,readable", [
    ("# 安全验证\n\n本节介绍设备的安全验证。复核人员负责签名。", True),
    ("# 设备使用规程\n\nIf a CAPTCHA appears during setup, notify the operator.", True),
    ("# 运维手册\n\n请完成安全验证。\n这句提示由仪器驱动显示，操作员应记录出现时间。", True),
    ("<html><body>captcha</body></html>", False),
    ("# 访问验证\n\n请完成安全验证后继续访问。", False),
    ("# WEB 应用防火墙\n\n当前正在对访问请求进行人机识别检测，向右滑动填充拼图", False),
])
def test_distinguish_authored_explanations_from_challenges(body, readable):
    assert _readable_web_content(body) is readable
