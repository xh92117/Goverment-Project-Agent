"""Bounded recovery of a frozen synthetic truncated checkpoint, without live calls."""

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, messages_from_dict
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from pydantic import Field
from test_ndt_adaptive_research import BODY, URL, batch
from test_ndt_research_handoff import HandoffWorker, restore
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import experts
from app.ndt.agent import NdtScopeMiddleware
from app.ndt.research import COMPACT_PROGRESS, ResearchMiddleware, ResearchRun
from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware
from deerflow.agents.middlewares.safety_finish_reason_middleware import SafetyFinishReasonMiddleware
from deerflow.config.subagents_config import ResearchBudgetConfig


def truncated():
    return AIMessage(
        id="truncated", content="",
        invalid_tool_calls=[{"id": "broken", "name": "research_progress", "args": '{"summary":"incomplete', "error": "invalid JSON"}],
        additional_kwargs={"tool_calls": [{"id": "broken", "function": {"name": "research_progress", "arguments": '{"summary":"incomplete'}}]},
        response_metadata={"finish_reason": "length"},
        usage_metadata={"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
    )


def graph_for(current, responses, *, scope=None):
    model = CaptureModel(responses=responses)
    middlewares = [DanglingToolCallMiddleware(), SafetyFinishReasonMiddleware()]
    if scope:
        middlewares.append(scope)
    middlewares.append(ResearchMiddleware(current.run, batch=current))
    graph = create_agent(model=model, tools=[current.progress_tool()], middleware=middlewares)
    return model, graph


def test_frozen_truncation_retries_through_real_graph_with_accounting_and_scope_checks():
    # This distributable fixture reproduces the failure shape, not a real-model trace.
    path = Path(__file__).parent / "fixtures/ndt/research_retry_truncation.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    assert row["fixture_kind"] == "synthetic-shape-compatible"
    assert hashlib.sha256(json.dumps({k: v for k, v in row.items() if k != "trace_sha256"}, ensure_ascii=False, sort_keys=True).encode()).hexdigest() == row["trace_sha256"]
    failed = messages_from_dict([row["model_responses"][0]])[0]
    assert failed.response_metadata["finish_reason"] == "length" and failed.invalid_tool_calls
    run, current = restore(row)
    run.config.max_model_calls = 10
    run.model_calls = 6
    source = next(s for s in current.task.evidence.values() if "openstd" in s["url"] and "2023" in s["content"][:80])
    normalized = " ".join(source["content"].split())
    start = normalized.index("发布日期")
    quote = normalized[start:normalized.index("主管部门", start)].strip()
    corrected = AIMessage(content="", tool_calls=[{"name": "research_progress", "id": "corrected", "args": {
        "outcome": "needs_more", "summary": "已确认新版本实施日期；其他目标仍需核验。",
        "claims": [{"goal_id": "g1", "evidence_id": source["evidence_id"], "quote": quote}],
        "gaps": ["其余原始验收问题尚未交付有效引用"], "next_strategy": "沿用原任务补交其余目标的原文依据。",
    }}], usage_metadata={"input_tokens": 100, "output_tokens": 80, "total_tokens": 180})
    checked = []

    async def bind(**kwargs):
        pass

    async def revalidate():
        checked.append(run.model_calls)

    scope = NdtScopeMiddleware(SimpleNamespace(bind=bind, conversation_inputs=[], invalidated_actions=set(), revalidate_evidence=revalidate,
        report_delivery_from_messages=AsyncMock(return_value=None)), recover_context=False)
    model, graph = graph_for(current, [failed, corrected], scope=scope)
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="交接已读事实")]}, config={"recursion_limit": 60}))
    assert current.report["outcome"] == "needs_more" and current.report["gaps"]
    assert current.report["claims"][0]["quote"] == quote
    assert run.model_calls == 8 and run.tokens == failed.usage_metadata["total_tokens"] + 180
    assert run.unknown_usage_calls == 0 and checked.count(7) >= 2
    assert len(model.captured) == 2 and model.bound_names == ["research_progress"]
    sanitized = next(m for m in model.captured[1] if isinstance(m, AIMessage) and m.id == failed.id)
    assert sanitized.additional_kwargs["research_handoff_retry"]
    assert not sanitized.invalid_tool_calls and not sanitized.tool_calls
    assert "tool_calls" not in sanitized.additional_kwargs and "function_call" not in sanitized.additional_kwargs
    assert sanitized.usage_metadata == failed.usage_metadata
    assert any(COMPACT_PROGRESS in m.content for m in model.captured[1] if isinstance(m, HumanMessage))
    assert "已确认新版本实施日期" in result["messages"][-1].content
    assert current.take("web_search") == "checkpoint_submitted"
    assert run.model_attempt(lead=True) and run.model_attempt(lead=True) and not run.model_attempt(lead=True)
    current.close()
    assert run.reserved == {"web_search": 0, "web_fetch": 0}


def test_second_truncation_stops_even_with_spare_budget_and_keeps_fallback():
    run = ResearchRun(ResearchBudgetConfig(max_model_calls=20))
    current = batch(run)
    current.source(URL, BODY)
    model, graph = graph_for(current, [truncated(), truncated().model_copy(update={"id": "second"})])
    asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="task")]}, config={"recursion_limit": 50}))
    assert len(model.captured) == 2 and run.model_calls == 2 and run.tokens == 60
    assert current.handoff_retry_used and current.handoff_only
    result = current.result("interrupted")
    assert not result["claims"] and result["outcome"] == "partial"
    assert result["source_handoff"]["sources"][0]["url"] == URL
    assert current.take("web_fetch") == "checkpoint_required"


class TruncatingWorker(HandoffWorker):
    truncated_once: bool = Field(default=False)

    def _generate(self, messages, *args, **kwargs):
        if self.bound_names == ["research_progress"] and not self.truncated_once:
            self.truncated_once = True
            self.captured.append(list(messages))
            return ChatResult(generations=[ChatGeneration(message=truncated())])
        result = super()._generate(messages, *args, **kwargs)
        result.generations[0].message.usage_metadata = {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30}
        return result


def test_real_executor_hands_off_and_accounts_both_attempts(ndt, monkeypatch):
    run = ResearchRun(ResearchBudgetConfig(max_model_calls=7))
    run.model_calls = 1  # Four worker calls remain; two are reserved for the lead.
    monkeypatch.setattr(experts, "ResearchRun", lambda _: run)
    selected = [
        StructuredTool.from_function(lambda query: {"status": "ok", "results": [{"url": URL}]}, name="web_search", description="search"),
        StructuredTool.from_function(lambda url: {"status": "ok", "content": BODY}, name="web_fetch", description="fetch"),
    ]
    worker = TruncatingWorker(responses=[])
    delegate, _ = real_delegate(ndt, monkeypatch, worker, integrations=selected)
    usage = []
    runtime = SimpleNamespace(config={"callbacks": [SimpleNamespace(record_external_llm_usage_records=usage.extend)]}, tool_call_id="retry-checkpoint")
    result = asyncio.run(delegate("temporary", "Check scope", role="researcher", tool_names=["web_search", "web_fetch"], research_goals=["scope"], runtime=runtime))
    assert result["execution_status"] == "completed"
    assert result["research"]["outcome"] == "ready_for_review" and result["research"]["claims"]
    assert len(worker.captured) == 4 and run.model_calls == 5
    assert run.used == {"web_search": 1, "web_fetch": 1} and run.reserved == {"web_search": 0, "web_fetch": 0}
    assert run.tokens == 120 and run.unknown_usage_calls == 0
    assert sum(record["total_tokens"] for record in usage) == 120
    assert not next(iter(run.tasks.values())).active


@pytest.mark.parametrize("boundary", ["model_limit", "deadline", "closed", "submitted"])
def test_retry_respects_existing_execution_boundaries(boundary):
    run = ResearchRun(ResearchBudgetConfig(max_model_calls=10))
    current = batch(run)
    if boundary == "model_limit":
        run.model_calls = 8
    elif boundary == "deadline":
        run.deadline = 0
    elif boundary == "closed":
        current.close()
    else:
        current.report = {"outcome": "needs_more"}
    middleware = ResearchMiddleware(run, batch=current)
    assert asyncio.run(middleware.aafter_agent({"messages": [truncated()]}, None)) is None
    assert not current.handoff_retry_used


@pytest.mark.parametrize("kind", ["content_filter", "stop", "safety_termination", "loop_termination", "deerflow_error_fallback", "refusal", "different_tool", "mixed_valid_calls", "lead"])
def test_only_truncated_worker_checkpoint_is_retried(kind):
    current = batch(ResearchRun(ResearchBudgetConfig()))
    middleware = ResearchMiddleware(current.run, batch=current) if kind != "lead" else ResearchMiddleware(current.run, lead=True)
    message = truncated()
    if kind in {"content_filter", "stop"}:
        message.response_metadata["finish_reason"] = kind
    elif kind in {"safety_termination", "loop_termination", "deerflow_error_fallback", "refusal"}:
        message.additional_kwargs[kind] = True
    elif kind == "different_tool":
        message.invalid_tool_calls[0]["name"] = "web_fetch"
    elif kind == "mixed_valid_calls":
        message.tool_calls = [{"name": "web_search", "args": {"query": "scope"}, "id": "valid", "type": "tool_call"}]
    assert asyncio.run(middleware.aafter_agent({"messages": [message]}, None)) is None
    assert not current.handoff_retry_used


def test_retried_graph_rechecks_permissions_before_second_model_call():
    run = ResearchRun(ResearchBudgetConfig())
    current = batch(run)
    checks = []

    async def bind(**kwargs):
        pass

    async def revalidate():
        checks.append(True)
        if len(checks) == 3:
            raise PermissionError("Evidence permission revoked between attempts")

    scope = NdtScopeMiddleware(SimpleNamespace(bind=bind, conversation_inputs=[], invalidated_actions=set(), revalidate_evidence=revalidate,
        report_delivery_from_messages=AsyncMock(return_value=None)), recover_context=False)
    model, graph = graph_for(current, [truncated()], scope=scope)
    with pytest.raises(PermissionError):
        asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="task")]}, config={"recursion_limit": 50}))
    assert len(model.captured) == 1 and run.model_calls == 1


@pytest.mark.parametrize("boundary", ["model_limit", "deadline"])
def test_budget_is_rechecked_if_it_changes_after_retry_is_queued(boundary):
    from langchain.agents.middleware.types import ModelRequest

    run = ResearchRun(ResearchBudgetConfig(max_model_calls=10))
    current = batch(run)
    middleware = ResearchMiddleware(run, batch=current)
    request = ModelRequest(model=CaptureModel(responses=[]), tools=[current.progress_tool()], messages=[])
    called = []

    async def handler(request):
        called.append(request)
        raise AssertionError("Must not reach provider")

    async def check():
        update = await middleware.aafter_agent({"messages": [truncated()]}, None)
        assert update["jump_to"] == "model"
        if boundary == "model_limit":
            run.model_calls = 8  # Another worker consumed the last shared slot.
        else:
            run.deadline = 0
        response = await middleware.awrap_model_call(request, handler)
        assert response.result and not called
        assert current.stop_reason in {"research_deadline", "run_model_budget_exhausted"}

    asyncio.run(check())


def test_cancellation_during_retry_does_not_start_another_attempt():
    from langchain.agents.middleware.types import ModelRequest

    run = ResearchRun(ResearchBudgetConfig(max_model_calls=10))
    current = batch(run)
    middleware = ResearchMiddleware(run, batch=current)
    request = ModelRequest(model=CaptureModel(responses=[]), tools=[current.progress_tool()], messages=[])
    called = []

    async def handler(request):
        called.append(request)
        raise asyncio.CancelledError

    async def check():
        assert await middleware.aafter_agent({"messages": [truncated()]}, None)
        with pytest.raises(asyncio.CancelledError):
            await middleware.awrap_model_call(request, handler)
        assert await middleware.aafter_agent({"messages": [truncated()]}, None) is None
        assert len(called) == 1 and run.model_calls == 1 and run.unknown_usage_calls == 1

    asyncio.run(check())


def test_quote_whitespace_is_compacted_without_mutating_source_or_loosening_validation():
    current = batch(ResearchRun(ResearchBudgetConfig()))
    body = "发布日期\n \n2023-11-27\n \n实施日期\n \n2024-06-01。另有必须保留的适用条件。"
    evidence_id = current.source(URL, body)

    async def check():
        tool = current.progress_tool()
        invalid = await tool.ainvoke({"outcome": "complete", "summary": "scope", "claims": [{"goal_id": "g1", "evidence_id": evidence_id, "quote": "发布日期2023-11-27实施日期2024-06-01。"}]})
        assert invalid["status"] == "rejected"
        accepted = await tool.ainvoke({"outcome": "complete", "summary": "scope", "claims": [{"goal_id": "g1", "evidence_id": evidence_id, "quote": body}]})
        assert accepted["status"] == "recorded"
        assert current.report["claims"][0]["quote"] == " ".join(body.split())
        assert current.task.evidence[evidence_id]["content"] == body
        assert current.task.evidence[evidence_id]["content_hash"] == hashlib.sha256(body.encode()).hexdigest()

    asyncio.run(check())
