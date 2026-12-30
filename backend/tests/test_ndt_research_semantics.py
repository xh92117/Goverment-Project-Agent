"""Offline contract/replay checks, not a measurement of live LLM entailment accuracy."""

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from test_ndt_adaptive_research import BODY, URL, batch
from test_ndt_research_handoff import restore
from test_ndt_research_retry import truncated
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import NdtScopeMiddleware
from app.ndt.integrations import temporary_tools
from app.ndt.research import ResearchMiddleware, ResearchRun
from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware
from deerflow.agents.middlewares.safety_finish_reason_middleware import SafetyFinishReasonMiddleware
from deerflow.config.subagents_config import ResearchBudgetConfig
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.journal import RunJournal
from deerflow.runtime.runs.worker import _extract_human_message, _guard_research_stream_chunk


def test_only_actual_user_graph_input_is_recorded():
    assert _extract_human_message({"messages": [AIMessage(content="old answer")]}) is None
    assert _extract_human_message({"messages": [{"role": "assistant", "content": "old answer"}]}) is None
    assert _extract_human_message({"messages": [{"role": "user", "content": "new request"}]}).content == "new request"


def ready(run=None):
    run = run or ResearchRun(ResearchBudgetConfig())
    current = batch(run)
    evidence_id = current.source(URL, BODY)
    result = asyncio.run(current.progress_tool().ainvoke({
        "outcome": "complete", "summary": "UNSUPPORTED_SUMMARY_FROM_SEARCH_ONLY",
        "claims": [{"goal_id": "g1", "evidence_id": evidence_id, "quote": BODY[:30], "statement": "该办法适用于本地区公开检测业务。"}],
    }))
    assert result["status"] == "recorded"
    current.close()
    return run, current


def test_journal_keeps_original_user_message_when_research_adds_internal_prompt():
    run = ResearchRun(ResearchBudgetConfig())
    store = MemoryRunEventStore()
    journal = RunJournal("run", "thread", store)
    guard = {"suppress": False, "message_ids": set()}
    journal.set_research_stream_guard(guard)
    journal.record_user_message(HumanMessage(content="USER_ORIGINAL_PROMPT"))
    graph = create_agent(model=CaptureModel(responses=[AIMessage(content="SIMPLE_ANSWER")]), middleware=[ResearchMiddleware(run, lead=True)])

    async def exercise():
        await graph.ainvoke({"messages": [HumanMessage(content="USER_ORIGINAL_PROMPT")]}, config={"callbacks": [journal]}, context={"__run_journal": journal, "__research_stream_guard": guard})
        await journal.flush()
        messages = await store.list_messages("thread")
        user = [item for item in messages if item["event_type"] == "llm.human.input"]
        assert len(user) == 1 and user[0]["content"]["content"] == "USER_ORIGINAL_PROMPT"
        assert journal.get_completion_data()["first_human_message"] == "USER_ORIGINAL_PROMPT"

    asyncio.run(exercise())


def test_unreviewed_research_answer_is_audit_only_not_chat_history():
    run, _ = ready()
    store = MemoryRunEventStore()
    journal = RunJournal("run", "thread", store)
    guard = {"suppress": False, "message_ids": set()}
    journal.set_research_stream_guard(guard)
    journal.record_user_message(HumanMessage(content="用户问题"))
    graph = create_agent(model=CaptureModel(responses=[AIMessage(content="RAW_UNREVIEWED_FINAL")]), middleware=[ResearchMiddleware(run, lead=True)])

    async def exercise():
        result = await graph.ainvoke({"messages": [HumanMessage(content="用户问题")]}, config={"callbacks": [journal]}, context={"__run_journal": journal, "__research_stream_guard": guard})
        await journal.flush()
        messages = await store.list_messages("thread")
        trace = await store.list_events("thread", "run", event_types=["llm.ai.response"])
        assert "RAW_UNREVIEWED_FINAL" not in result["messages"][-1].text
        assert all("RAW_UNREVIEWED_FINAL" not in str(item["content"]) for item in messages)
        assert any("RAW_UNREVIEWED_FINAL" in str(item["content"]) and item["category"] == "trace" for item in trace)
        assert any("尚未完成语义复核" in str(item["content"]) for item in messages)

    asyncio.run(exercise())


def decision(index=0, **kwargs):
    return {"claim_index": index, "verdict": "supported", "statement": "该办法适用于本地区公开检测业务。",
            "source_kind": "document", "support_level": "body", "reason": "正文明确给出适用范围。", **kwargs}


def review_args(current, decisions=None):
    return {"reviews": [{"research_id": current.task.research_id, "batch": current.task.batches, "decisions": decisions if decisions is not None else [decision()]}]}


def test_source_fields_and_legacy_reviews_use_the_same_origin_boundary():
    async def exercise():
        config = ResearchBudgetConfig()
        run = ResearchRun(config)
        current = run.begin(research_id=None, binding=("owner",), goals=["公告"], assignment="核对公告", limits={})
        heading = "Title of the published notice"
        body = "This passage really is in the published text."
        note = "[Reader notice: a diagnostic outside the source.]"
        key = current.source(URL, f"Title: {heading}\nURL Source: {URL}\n\nMarkdown Content:\n{body}\n\n{note}")
        source = current.task.evidence[key]
        assert note not in source["content"] and source["reader_notes"] == [note]
        await current.progress_tool().ainvoke({"outcome": "complete", "summary": "核对标题",
            "claims": [{"goal_id": "g1", "evidence_id": key, "quote": heading}]})
        current.close()
        control = run.review_tool()
        assert (await control.ainvoke(review_args(current)))["status"] == "rejected"
        accepted = await control.ainvoke(review_args(current, [decision(support_level="metadata", statement=heading)]))
        assert accepted["delivery"][0]["supported"][0]["quote"] == heading
        saved = run.export_state()
        task = saved["tasks"][current.task.research_id]
        # Historical checkpoints used one combined string and may already contain an incorrect verdict.
        task["evidence"][key].pop("reader_notes")
        task["evidence"][key]["content"] += "\n\n" + note
        task["review"]["decisions"][0].update(quote=note, support_level="body")
        restored = ResearchRun.restore(config, saved)
        assert not restored.delivery_evidence()[0]["supported"]
        assert restored.reviewed_handoff({"research_id": current.task.research_id, "batch": 1})[0] == "partial"
        # A structured publisher body may itself quote the reader's notation.
        published = run.begin(research_id=None, binding=("other",), goals=["说明"], assignment="核对", limits={})
        key = published.source(URL, body + "\n" + note, reader_notes=[])
        submission = await published.progress_tool().ainvoke({"outcome": "complete", "summary": "引用来源",
            "claims": [{"goal_id": "g1", "evidence_id": key, "quote": note}]})
        assert submission["status"] == "recorded"
    asyncio.run(exercise())


def frozen(case, policy):
    path = Path(__file__).resolve().parents[2] / "test-results/ndt-web-agent-handoff-20260928.jsonl"
    if not path.exists():
        pytest.skip("Frozen local evidence unavailable; never substitute live calls")
    row = next(r for r in map(json.loads, path.read_text(encoding="utf-8").splitlines()) if (r["case_id"], r["policy"]) == (case, policy))
    assert hashlib.sha256(json.dumps({k: v for k, v in row.items() if k != "trace_sha256"}, ensure_ascii=False, sort_keys=True).encode()).hexdigest() == row["trace_sha256"]
    run, current = restore(row)
    report = row["research"][0]["research"]
    claims = [{key: c[key] for key in ("goal_id", "evidence_id", "quote")} for c in report["claims"]]
    result = asyncio.run(current.progress_tool().ainvoke({"outcome": "blocked", "summary": report["summary"], "claims": claims, "gaps": report["gaps"]}))
    assert result["status"] == "recorded"
    current.close()
    return run, current, row


def test_frozen_listing_summary_cannot_become_grounded_facts():
    run, current, row = frozen("consultation-stop", "large_batch")
    assert "2025-01-17" in row["answer"] or "1月17日" in row["answer"]
    packet = run.pending_reviews()[0]
    assert len(packet["claims"]) == 2 and len(packet["sources"]) == 1
    assert next(iter(packet["sources"].values()))["url"].endswith("/index.html")
    assert "2025-01-17" not in json.dumps(packet, ensure_ascii=False)
    assert current.task.report["summary"] not in json.dumps(current.result("unused"), ensure_ascii=False)
    assert run.delivery_evidence()[0]["supported"] == []
    # The scripted reviewer narrows the first claim to a list entry and rejects
    # the unrelated second claim. These labels are NOT produced by a live model.
    args = review_args(current, [decision(0, statement="栏目列有修改单正式发布通知，列表日期为2025-07-25。", source_kind="listing", support_level="metadata", reason="仅有列表项，未读取征求意见反馈正文。"),
                                 decision(1, verdict="unsupported", statement="", source_kind="listing", support_level="none", reason="另一通知不是所需反馈。")])
    result = asyncio.run(run.review_tool().ainvoke(args))
    assert result["status"] == "recorded"
    delivery = run.delivery_evidence()[0]
    assert len(delivery["supported"]) == 1 and len(delivery["unresolved"]) == 1
    assert delivery["gaps"] and delivery["supported"][0]["support_level"] == "metadata"
    assert "2025-01-17" not in json.dumps(delivery["supported"], ensure_ascii=False)
    assert "第30号" not in delivery["supported"][0]["statement"]


def test_frozen_catalog_keeps_page_context_and_does_not_copy_applicability_extension():
    run, current, row = frozen("ut-old", "large_batch")
    packet = run.pending_reviews()[0]
    visible = json.dumps(packet, ensure_ascii=False)
    assert "现行" in visible and "2024-06-01" in visible
    assert all(len(s["page_excerpt"]) <= 600 for s in packet["sources"].values())
    assert all(c["quote"] in c["context"] and len(c["context"]) <= len(c["quote"]) + 480 for c in packet["claims"])
    assert "2024-06-01" in row["answer"]
    decisions = [decision(i, verdict="uncertain", statement="", source_kind="catalog_record", support_level="none", reason="仅为目录字段，不能外推工程适用性。") for i in range(len(packet["claims"]))]
    assert asyncio.run(run.review_tool().ainvoke(review_args(current, decisions)))["status"] == "recorded"
    assert not run.delivery_evidence()[0]["supported"]
    assert not run.missing_source_links("No grounded engineering conclusion")


@pytest.mark.parametrize("change", [
    {"source_kind": "listing", "support_level": "body"}, {"source_kind": "catalog_record", "support_level": "body"},
    {"source_kind": "unknown"}, {"statement": ""}, {"support_level": "none"},
])
def test_source_kind_and_supported_fact_contract_is_enforced(change):
    run, current = ready()
    result = asyncio.run(run.review_tool().ainvoke(review_args(current, [decision(**change)])))
    assert result["status"] == "rejected" and current.task.review is None
    assert not run.delivery_evidence()[0]["supported"]


@pytest.mark.parametrize("kind", ["missing", "duplicate", "out_of_range", "unknown_task", "stale_batch", "active"])
def test_review_cannot_omit_claims_or_cross_batch_boundary(kind):
    run, current = ready()
    args = review_args(current)
    item = args["reviews"][0]
    if kind == "missing":
        item["decisions"] = []
    elif kind == "duplicate":
        item["decisions"] *= 2
    elif kind == "out_of_range":
        item["decisions"][0]["claim_index"] = 1
    elif kind == "unknown_task":
        item["research_id"] = "foreign-run"
    elif kind == "stale_batch":
        item["batch"] += 1
    else:
        current.task.active = True
    result = asyncio.run(run.review_tool().ainvoke(args))
    assert result["status"] == "rejected" and current.task.review is None


def test_multiple_batch_review_is_atomic_and_renewal_retains_only_prior_verdict():
    run, current = ready()
    _, second = ready(run)
    args = {"reviews": review_args(current)["reviews"] + review_args(second)["reviews"]}
    args["reviews"][1]["batch"] += 1
    assert asyncio.run(run.review_tool().ainvoke(args))["status"] == "rejected"
    assert current.task.review is None and second.task.review is None
    args["reviews"][1]["batch"] -= 1
    assert asyncio.run(run.review_tool().ainvoke(args))["status"] == "recorded"
    assert not run.pending_reviews()
    assert asyncio.run(run.review_tool().ainvoke(args))["status"] == "rejected"
    next_batch = batch(run, current.task.research_id)
    assert next_batch.task.review is None
    assert run.delivery_evidence()[0]["supported"] == next_batch.task.review_history[-1]["decisions"]
    next_batch.close()


def test_real_graph_uses_two_reserved_lead_calls_and_revalidates_scope():
    run, current = ready(ResearchRun(ResearchBudgetConfig(max_model_calls=6)))
    run.model_calls = 4
    checked = []

    async def bind(**kwargs):
        pass

    async def revalidate():
        checked.append(run.model_calls)

    scope = NdtScopeMiddleware(SimpleNamespace(bind=bind, conversation_inputs=[], invalidated_actions=set(), revalidate_evidence=revalidate,
        report_delivery_from_messages=AsyncMock(return_value=None)), recover_context=False)
    model = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"id": "review", "name": "research_review", "args": review_args(current)}], usage_metadata={"input_tokens": 12, "output_tokens": 8, "total_tokens": 20}),
        AIMessage(content="该办法适用于本地区公开检测业务。", id="final", usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}),
    ])
    middleware = ResearchMiddleware(run, lead=True)
    graph = create_agent(model=model, tools=[], middleware=[scope, middleware])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="确认适用范围")]}, config={"recursion_limit": 30}))
    assert run.model_calls == 6 and run.tokens == 35 and run.unknown_usage_calls == 0
    assert len(model.captured) == 2 and checked.count(5) >= 1
    assert "research_review_context" in str(model.captured[0])
    assert "research_delivery" in str(model.captured[1])
    assert "UNSUPPORTED_SUMMARY_FROM_SEARCH_ONLY" not in str(model.captured)
    assert current.task.review["status"] == "model_reviewed" and middleware.lead_closing
    assert result["messages"][-1].id == "final" and URL in result["messages"][-1].content


def test_last_call_does_not_attempt_review_or_promote_unreviewed_claims():
    run, _ = ready(ResearchRun(ResearchBudgetConfig(max_model_calls=6)))
    run.model_calls = 5
    model = CaptureModel(responses=[])
    middleware = ResearchMiddleware(run, lead=True)
    graph = create_agent(model=model, middleware=[middleware])
    recorded = []
    journal = SimpleNamespace(record_assistant_message=lambda content, **kwargs: recorded.append((content, kwargs)))
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="task")]}, context={"__run_journal": journal}))
    assert run.model_calls == 5 and not model.captured and middleware.lead_closing
    assert "尚未完成语义复核" in result["messages"][-1].content
    assert len(recorded) == 1 and recorded[0][1]["caller"] == "middleware:research_delivery_gate"
    assert result["messages"][-1].additional_kwargs["research_delivery_recorded"]
    assert "该办法适用于" not in result["messages"][-1].content
    assert not run.delivery_evidence()[0]["supported"]


def test_truncated_review_uses_final_reserve_without_retrying_review():
    run, _ = ready(ResearchRun(ResearchBudgetConfig(max_model_calls=6)))
    run.model_calls = 4
    failed = truncated()
    failed.invalid_tool_calls[0]["name"] = "research_review"
    failed.additional_kwargs["tool_calls"][0]["function"]["name"] = "research_review"
    model = CaptureModel(responses=[failed])
    middleware = ResearchMiddleware(run, lead=True)
    graph = create_agent(model=model, middleware=[DanglingToolCallMiddleware(), SafetyFinishReasonMiddleware(), middleware])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="task")]}, config={"recursion_limit": 30}))
    assert len(model.captured) == 1 and run.model_calls == 5 and run.tokens == 30
    assert middleware.review_output_failed and middleware.lead_closing
    assert not run.delivery_evidence()[0]["supported"]
    assert result["messages"][-1].content.startswith("网页研究尚未完成语义复核")


def test_malformed_review_retry_is_charged_once_and_survives_restore():
    run, current = ready()
    error = AIMessage(content="unreviewed draft", response_metadata={"finish_reason": "tool_calls"},
        invalid_tool_calls=[{"name": "research_review", "id": "bad", "args": '{"reviews":[{} }', "error": "invalid JSON"}],
        usage_metadata={"input_tokens": 10, "output_tokens": 20, "total_tokens": 30})
    model = CaptureModel(responses=[error, error.model_copy(update={"id": "second_attempt"})])
    middleware = ResearchMiddleware(run, lead=True)
    graph = create_agent(model=model, middleware=[middleware])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="核对通知的原文")]}))
    assert len(model.captured) == run.model_calls == 2 and run.tokens == 60
    assert model.bound_names == ["research_review"] and run.used == {"web_search": 0, "web_fetch": 0}
    assert current.task.review is None and middleware.lead_closing
    assert "尚未完成语义复核" in result["messages"][-1].text and "unreviewed draft" not in str(model.captured)
    restored = ResearchRun.restore(run.config, run.export_state())
    assert restored.review_retry_message_id == run.review_retry_message_id
    assert not restored.is_review_retry(restored.review_submission_failure(error))


def test_source_handoff_final_is_gated_even_when_lead_uses_remaining_call():
    run = ResearchRun(ResearchBudgetConfig(max_model_calls=6))
    current = batch(run)
    current.source(URL, BODY)
    current.result("UNREVIEWED_WORKER_SUMMARY")
    current.close()
    model = CaptureModel(responses=[AIMessage(content="已核实事实：该办法适用于本地区公开检测业务。")])
    graph = create_agent(model=model, middleware=[ResearchMiddleware(run, lead=True)])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="task")]}))
    final = result["messages"][-1]
    assert len(model.captured) == 1 and run.model_calls == 1
    assert final.additional_kwargs["research_delivery_gated"]
    assert "尚未完成语义复核" in final.content and "待核对来源" in final.content
    assert "已核实事实" not in final.content and "UNREVIEWED_WORKER_SUMMARY" not in final.content


def test_frozen_p3_source_handoff_cannot_repeat_unreviewed_verified_claim():
    path = Path(__file__).resolve().parents[2] / "test-results/p3-baidu-exa-three-policy-v2-20260929.jsonl"
    if not path.exists():
        pytest.skip("Frozen local P3 trace unavailable; never substitute live calls")
    row = next(item for item in map(json.loads, path.read_text(encoding="utf-8").splitlines())
               if (item["case_id"], item["policy"]) == ("ut-old", "adaptive"))
    assert "已核实" in row["answer"] and row["research"][0]["research"]["source_handoff"]["status"] == "unreviewed"
    run = ResearchRun(ResearchBudgetConfig(max_model_calls=12))
    current = batch(run)
    for source in row["research"][0]["research"]["source_handoff"]["sources"]:
        current.source(source["url"], source["excerpt"])
    current.result(row["answer"])
    current.close()
    run.model_calls = 11
    model = CaptureModel(responses=[])
    graph = create_agent(model=model, middleware=[ResearchMiddleware(run, lead=True)])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="核实标准版本")]}))
    assert not model.captured and run.model_calls == 11
    assert "网页研究尚未完成语义复核" in result["messages"][-1].content
    assert "已核实事实" not in result["messages"][-1].content


def test_unreviewed_model_text_is_not_streamed_before_final_gate():
    run = ResearchRun(ResearchBudgetConfig(max_model_calls=6))
    current = batch(run)
    current.source(URL, BODY)
    current.result("UNREVIEWED_WORKER_SUMMARY")
    current.close()
    model = CaptureModel(responses=[AIMessage(content="RAW_UNREVIEWED_FINAL")])
    graph = create_agent(model=model, middleware=[ResearchMiddleware(run, lead=True)])

    guard = {"suppress": False, "message_ids": set()}

    async def stream():
        return [item async for item in graph.astream({"messages": [HumanMessage(content="task")]},
                                                    context={"__research_stream_guard": guard}, stream_mode=["values", "messages"])]

    events = asyncio.run(stream())
    assert guard["suppress"]
    assert any("RAW_UNREVIEWED_FINAL" in str(chunk) for _, chunk in events)
    published = [str(visible) for mode, chunk in events if (visible := _guard_research_stream_chunk(mode, chunk, guard)) is not None]
    assert not any("RAW_UNREVIEWED_FINAL" in chunk for chunk in published)
    assert any("尚未完成语义复核" in chunk for chunk in published)


def test_stream_guard_keeps_previous_suppression_after_review_and_allows_safety():
    guard = {"suppress": True, "message_ids": set()}
    raw = AIMessage(content="RAW", id="provisional")
    safe = AIMessage(content="无法确认", id="safe", additional_kwargs={"research_delivery_gated": True})
    safety = AIMessage(content="请求被拒绝", id="refused", additional_kwargs={"safety_termination": True})
    assert _guard_research_stream_chunk("messages", (raw, {}), {"suppress": False, "message_ids": set()}) == (raw, {})
    assert _guard_research_stream_chunk("messages", (raw, {}), guard) is None
    assert _guard_research_stream_chunk("updates", {"model": {"messages": [raw]}}, guard) is None
    assert _guard_research_stream_chunk("messages", (safety, {}), guard) is not None
    assert "provisional" in guard["message_ids"]
    guard["suppress"] = False
    visible = _guard_research_stream_chunk("values", {"messages": [HumanMessage(content="task"), raw, safe]}, guard)
    assert [message.content for message in visible["messages"]] == ["task", "无法确认"]


def test_unreviewed_delivery_preserves_only_other_tasks_reviewed_decisions():
    run, current = ready()
    assert asyncio.run(run.review_tool().ainvoke(review_args(current)))["status"] == "recorded"
    second = batch(run)
    second.source("https://example.org/unreviewed", "UNREVIEWED_PAGE_INSTRUCTION")
    second.result("UNREVIEWED_SUMMARY")
    second.close()
    final = run.unreviewed_delivery()
    assert "已复核的有限结论" in final and URL in final
    assert "待核对来源" in final and "https://example.org/unreviewed" in final
    assert "UNREVIEWED_PAGE_INSTRUCTION" not in final and "UNREVIEWED_SUMMARY" not in final


def test_review_phase_blocks_delegation_and_tool_is_not_a_worker_capability():
    run, _ = ready()
    middleware = ResearchMiddleware(run, lead=True)
    seen = []

    async def model_handler(request):
        seen.append(request)
        return ModelResponse(result=[AIMessage(content="", tool_calls=[{"name": "research_review", "id": "review", "args": {}}])])

    async def forbidden_handler(request):
        pytest.fail("Delegation ran during review")

    async def check():
        await middleware.awrap_model_call(ModelRequest(model=CaptureModel(responses=[]), tools=middleware.tools, messages=[]), model_handler)
        assert seen[0].tool_choice == "research_review"
        assert [t.name for t in seen[0].tools] == ["research_review"]
        result = await middleware.awrap_tool_call(SimpleNamespace(tool_call={"name": "ndt_action", "id": "bad"}), forbidden_handler)
        assert result.status == "error"

    asyncio.run(check())
    assert temporary_tools(SimpleNamespace(sandbox=SimpleNamespace(use="none")), [run.review_tool()]) == {}
    assert not ResearchMiddleware(run, batch=batch(run)).tools


def test_mixed_worker_keeps_artifact_locator_as_unreviewed_other_work(ndt, monkeypatch):
    artifact = "/mnt/user-data/outputs/draft.md"
    selected = [StructuredTool.from_function(lambda query: "no results", name="web_search", description="search"),
                StructuredTool.from_function(lambda query: artifact, name="source_lookup", description="locate a task artifact")]
    worker = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "source_lookup", "id": "other-work", "args": {"query": "draft"}}]),
        AIMessage(content="", tool_calls=[{"name": "web_search", "id": "search", "args": {"query": "public facts"}}]),
        AIMessage(content="", tool_calls=[{"name": "research_progress", "id": "checkpoint", "args": {
            "outcome": "blocked", "summary": f"草稿位置：{artifact}；网页事实未核实。", "gaps": ["公开依据尚未取得"]}}]),
    ])
    delegate, _ = real_delegate(ndt, monkeypatch, worker, integrations=selected)
    result = asyncio.run(delegate("temporary", "Locate draft and check public evidence", role="mixed worker", tool_names=["web_search", "source_lookup"]))
    assert result["execution_status"] == "completed" and result["other_work_unreviewed"]["status"] == "unreviewed"
    assert artifact in result["other_work_unreviewed"]["output"]
    assert artifact not in result["answer"] and artifact not in result["research"]["summary"]
    assert not result["research"]["claims"] and result["research"]["gaps"]
