"""Frozen report paging must preserve coverage, permissions and every admission."""

import asyncio
import json
from functools import partial
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from test_ndt_phase_approvals import setup
from test_ndt_report_semantics import SOURCE, model_review, request, seed
from test_ndt_report_validation import create, receipt
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.approvals import ApprovalMiddleware
from app.ndt.models import NdtPublishedAnalysisResultRow
from app.ndt.orchestrator import graph
from app.ndt.report_review import MAX_CONTEXT_CHARS, review_report_handoff
from app.ndt.research import ResearchMiddleware, ResearchRun
from deerflow.config.subagents_config import ResearchBudgetConfig


async def long_report(ndt, *, bad=False):
    saved, _, _ = await seed(ndt)
    text = "\n".join([SOURCE * 16] * 130 + (["厚度为12.5 mm。"] if bad else []))
    assert len(text) > 60000
    action = create(saved["data"]["published_result_ids"], text, key="long-report")
    report = await ndt.execute(action)
    assert report["state"] == "succeeded"
    delivery = (await ndt.review_report_delivery(await receipt(ndt, [report])))["report_delivery"]
    return delivery, len(text.splitlines()) + 1


def page_response(req, *, malformed=False):
    payload = json.loads(req.messages[0].content)
    assert len(req.messages[0].content) <= MAX_CONTEXT_CHARS
    reports = []
    for report in payload["reports"]:
        evidence = next(e["evidence_id"] for e in report["evidence"] if e["text"] == SOURCE)
        reports.append({"report_index": report["report_index"], "checks": [{
            "block_index": block["block_index"], "claim_type": "none" if block["field"] == "title" else "result",
            "verdict": "not_applicable" if block["field"] == "title" else "supported",
            "source_ids": [] if block["field"] == "title" else [evidence], "reason": "合成离线模型复核。"}
            for block in report["blocks"]]})
    if malformed:
        reports[0]["checks"].pop()
    return model_review({"reports": reports})


@pytest.mark.asyncio
@pytest.mark.parametrize("lines,pages", [(1, 1), (130, 3), (513, 9)])
async def test_graph_review_charges_each_page_once(ndt, tmp_path, monkeypatch, lines, pages):
    _, delivery, _ = await seed(ndt, "\n".join([SOURCE] * lines))
    engine, _, control = await setup(tmp_path)
    try:
        run = control.research = ResearchRun(ResearchBudgetConfig(max_reserved_tokens=1000, model_call_token_reserve=50),
                                             persist_budget=control.persist, budget_policy_version=1)
        run.before_model_send = control.before_model_send
        approval = ApprovalMiddleware(control, graph_managed=True)
        invoke = graph._wrap([approval.awrap_model_call], partial(graph._reserve, run))
        sent = []

        async def provider(req):
            sent.append(req.tool_choice)
            assert run.has_active_model_admission()
            assert approval.phase_info()["model_calls"] == run.model_calls == len(sent)
            assert sum(run.model_reservations.values()) == 50
            return page_response(req)

        monkeypatch.setattr(graph, "_provider", provider)
        assert not run.has_active_model_admission()
        response = await review_report_handoff(request(), invoke, ndt, delivery, research_run=run, approval_middleware=approval)
        reviewed = response.result[-1].additional_kwargs["report_source_review"]
        assert reviewed["delivery_status"] == "passed", reviewed.get("reason")
        assert reviewed["pages_expected"] == reviewed["pages_reviewed"] == pages
        assert len(reviewed["reports"][0]["checks"]) == lines + 1
        assert sent == ["report_source_review"] * pages
        assert approval.phase_info()["model_calls"] == run.model_calls == pages
        assert run.tokens == response.result[-1].usage_metadata["total_tokens"] == 15 * pages
        assert not run.model_reservations and not run.unknown_usage_calls and not run.has_active_model_admission()
    finally:
        await engine.dispose()


@pytest.mark.parametrize("bad", [False, True])
def test_long_report_reviews_all_pages_once_and_cannot_hide_late_quantity(ndt, bad):
    async def exercise():
        delivery, blocks = await long_report(ndt, bad=bad)
        run = ResearchRun(ResearchBudgetConfig(max_reserved_tokens=1000, model_call_token_reserve=50), persist_budget=AsyncMock())
        calls = []
        async def provider(req):
            calls.append(req)
            assert run.model_calls == len(calls)
            return page_response(req)
        async def review(req):
            return await review_report_handoff(req, provider, ndt, delivery, research_run=run)
        response = await ResearchMiddleware(run, lead=True).awrap_model_call(request(), review)
        result = response.result[-1].additional_kwargs["report_source_review"]
        assert result["status"] == "model_reviewed" and result["pages_expected"] == result["pages_reviewed"] == len(calls)
        assert len(calls) >= 3
        assert sorted(c["block_index"] for c in result["reports"][0]["checks"]) == list(range(blocks))
        assert result["delivery_status"] == ("needs_revision" if bad else "passed")
        assert run.tokens == 15 * len(calls) == response.result[-1].usage_metadata["total_tokens"]
        assert not run.model_reservations and run.unknown_usage_calls == 0 and not run.has_active_model_admission()
        assert not result["engineering_approval"]
    asyncio.run(exercise())


def test_paging_budget_exhaustion_does_not_promote_partial_coverage(ndt):
    async def exercise():
        delivery, _ = await long_report(ndt)
        run = ResearchRun(ResearchBudgetConfig(max_reserved_tokens=70, model_call_token_reserve=50), persist_budget=AsyncMock())
        provider = AsyncMock(side_effect=page_response)
        async def review(req):
            return await review_report_handoff(req, provider, ndt, delivery, research_run=run)
        result = (await ResearchMiddleware(run, lead=True).awrap_model_call(request(), review)).result[-1]
        reviewed = result.additional_kwargs["report_source_review"]
        assert reviewed["status"] == "unreviewed" and reviewed["reason"] == "review_budget_exhausted"
        assert reviewed["pages_reviewed"] == 2 < reviewed["pages_expected"] and "reports" not in reviewed
        assert run.model_calls == provider.await_count == 2 and run.tokens == 30
        assert not run.model_reservations and run.unknown_usage_calls == 0
    asyncio.run(exercise())


def test_one_source_change_invalidates_every_page_and_stops_next_send(ndt):
    async def exercise():
        delivery, _ = await long_report(ndt)
        run = ResearchRun(ResearchBudgetConfig())
        calls = []
        async def provider(req):
            calls.append(req)
            response = page_response(req)
            async with ndt.sf() as session:
                row = await session.scalar(select(NdtPublishedAnalysisResultRow).where(
                    NdtPublishedAnalysisResultRow.owner_user_id == ndt.owner,
                    NdtPublishedAnalysisResultRow.project_id == ndt.project_id))
                row.snapshot_json = {**row.snapshot_json, "vendor_result": {"summary": "changed"}}
                await session.commit()
            return response
        async def review(req):
            return await review_report_handoff(req, provider, ndt, delivery, research_run=run)
        result = (await ResearchMiddleware(run, lead=True).awrap_model_call(request(), review)).result[-1]
        reviewed = result.additional_kwargs["report_source_review"]
        assert reviewed["status"] == "unreviewed" and reviewed["reason"] == "source_context_changed"
        assert len(calls) == run.model_calls == 1 and run.tokens == 15 and "reports" not in reviewed
    asyncio.run(exercise())


def test_a_missing_block_on_later_page_cannot_promote_earlier_pages(ndt):
    async def exercise():
        delivery, _ = await long_report(ndt)
        run = ResearchRun(ResearchBudgetConfig())
        calls = []
        async def provider(req):
            calls.append(req)
            return page_response(req, malformed=len(calls) == 2)
        async def review(req):
            return await review_report_handoff(req, provider, ndt, delivery, research_run=run)
        result = (await ResearchMiddleware(run, lead=True).awrap_model_call(request(), review)).result[-1]
        reviewed = result.additional_kwargs["report_source_review"]
        assert reviewed["status"] == "unreviewed" and reviewed["pages_reviewed"] == 1 and "reports" not in reviewed
        assert run.model_calls == len(calls) == 2 and run.tokens == 30 and run.unknown_usage_calls == 0
    asyncio.run(exercise())


def test_each_extra_page_respects_and_counts_real_phase_budget(ndt, tmp_path):
    async def exercise():
        delivery, _ = await long_report(ndt)
        engine, _, control = await setup(tmp_path)
        try:
            control.app_config.subagents.approvals.max_model_calls_per_phase = 2
            run = ResearchRun(ResearchBudgetConfig(), persist_budget=control.persist)
            control.research = run
            approval = ApprovalMiddleware(control)
            provider = AsyncMock(side_effect=page_response)
            async def review(req):
                return await review_report_handoff(req, provider, ndt, delivery,
                    research_run=run, approval_middleware=approval)
            async def budgeted(req):
                return await ResearchMiddleware(run, lead=True).awrap_model_call(req, review)
            result = (await approval.awrap_model_call(request(), budgeted)).result[-1]
            reviewed = result.additional_kwargs["report_source_review"]
            assert reviewed["status"] == "unreviewed" and reviewed["reason"] == "review_phase_blocked"
            assert approval.phase_info()["model_calls"] == run.model_calls == provider.await_count == 2
            assert run.tokens == 30 and not run.model_reservations
        finally:
            await engine.dispose()
    asyncio.run(exercise())


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
def test_nested_page_failure_is_counted_once_and_retains_unknown_reservation(failure):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig(max_reserved_tokens=100, model_call_token_reserve=50), persist_budget=AsyncMock())
        first = run.reserve_model_attempt(lead=True)
        async def outer():
            await run.settle_current_model_response(model_review({"reports": []}))
            second = run.reserve_model_attempt(lead=False)
            assert second is not None
            async def fail():
                raise failure()
            return await run.invoke_reserved(second, fail)
        with pytest.raises(failure):
            await run.invoke_reserved(first, outer)
        assert run.model_calls == 2 and run.tokens == 15 and run.unknown_usage_calls == 1
        assert sum(run.model_reservations.values()) == 50 and not run.has_active_model_admission()
    asyncio.run(exercise())
