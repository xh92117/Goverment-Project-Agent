"""Exercise the installed DDGS aggregation contract without network I/O."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest
from ddgs.exceptions import RatelimitException, TimeoutException

from app.ndt.research import ResearchRun
from app.ndt.web_access import LeadWebAccess
from deerflow.community.ddg_search import tools as provider
from deerflow.config.subagents_config import ResearchBudgetConfig


@pytest.fixture
def ddgs_engine(monkeypatch):
    from ddgs.ddgs import DDGS

    class Engine:
        provider = name = "test"
        calls = 0
        failure = None
        barrier = None
        delay = 0
        results = []

        def search(self, *args, **kwargs):
            self.calls += 1
            if self.barrier is not None:
                self.barrier.wait(timeout=3)
            if self.delay:
                time.sleep(self.delay)
            if self.failure is not None:
                raise self.failure
            return self.results

    engine = Engine()
    monkeypatch.setattr(DDGS, "_get_network_client", lambda _: None)
    monkeypatch.setattr(DDGS, "_get_engines", lambda *args: [engine])
    monkeypatch.setattr(provider, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    return engine


def test_real_ddgs_empty_result_is_not_a_provider_failure(ddgs_engine):
    result = json.loads(provider.web_search_tool.invoke({"query": "public example"}))
    assert result["status"] == "no_results"
    assert result["reason_code"] == "no_results"
    assert result["results"] == [] and "error" not in result
    assert ddgs_engine.calls == 1


@pytest.mark.asyncio
async def test_empty_search_reuses_only_the_same_effective_request_in_the_same_task(ddgs_engine, monkeypatch):
    settings = {"default_max_results": 2, "max_results": 3, "backend": "duckduckgo"}
    monkeypatch.setattr(provider, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: SimpleNamespace(model_extra=settings)))
    run = ResearchRun(ResearchBudgetConfig())
    selected = [provider.web_search_tool]
    scope = {"owner": "owner", "thread_id": "thread", "project_id": "", "assignment": "Public facts"}
    access = LeadWebAccess(selected, run, **scope)
    invalid = json.loads(await access.call("web_search", {"query": "  "}))
    assert "error" in invalid and ddgs_engine.calls == run.used["web_search"] == 0
    query = {"query": "public example"}
    assert json.loads(await access.call("web_search", query))["status"] == "no_results"
    saved = access.batch.export_state()
    restored = ResearchRun.restore(run.config, run.export_state())
    access = LeadWebAccess(selected, restored, state={"lead_web_batch": saved}, **scope)
    equivalent = json.loads(await access.call("web_search", {"query": "   public example   ", "max_results": 2}))
    assert equivalent["status"] == "no_results" and equivalent["cached_in_research"]
    changed_limit = json.loads(await access.call("web_search", {**query, "max_results": 20}))
    assert "cached_in_research" not in changed_limit
    same_limit = json.loads(await access.call("web_search", {**query, "max_results": 3}))
    assert same_limit["cached_in_research"]
    settings["backend"] = "brave"
    changed_engine = json.loads(await access.call("web_search", {**query, "max_results": 3}))
    assert "cached_in_research" not in changed_engine
    peer = LeadWebAccess(selected, restored, **scope)
    assert "cached_in_research" not in json.loads(await peer.call("web_search", {**query, "max_results": 3}))
    assert ddgs_engine.calls == restored.used["web_search"] == 4


@pytest.mark.parametrize("failure,reason", [
    (TimeoutError("connection timed out"), "provider_timeout"),
    (TimeoutException("request deadline exceeded"), "provider_timeout"),
    (ConnectionError("unreachable"), "provider_connection_failed"),
    (PermissionError("forbidden"), "provider_permission_denied"),
    (RatelimitException("limited"), "provider_rate_limited"),
    (RuntimeError("unknown failure"), "provider_failed"),
])
def test_real_ddgs_errors_keep_failure_identity(ddgs_engine, failure, reason):
    ddgs_engine.failure = failure
    result = json.loads(provider.web_search_tool.invoke({"query": "public example"}))
    assert result["status"] == "error" and result["code"] == "search_failed"
    assert result["reason_code"] == reason
    assert result["error_type"] == ("TimeoutException" if isinstance(failure, TimeoutError) else "DDGSException")
    assert str(failure) not in result["error"]


def test_nested_ddgs_no_results_exception_is_not_normal_empty(ddgs_engine):
    from ddgs.exceptions import DDGSException

    ddgs_engine.failure = DDGSException("No results found.")
    result = json.loads(provider.web_search_tool.invoke({"query": "public example"}))
    assert result["status"] == "error" and result["reason_code"] == "provider_failed"


def test_real_ddgs_deadline_cannot_misreport_unconsumed_candidates_as_empty(ddgs_engine, monkeypatch):
    ddgs_engine.delay = 1.2
    ddgs_engine.results = [{"title": "Late result", "href": "https://example.com/late", "body": "Public result"}]
    config = SimpleNamespace(model_extra={"timeout": 1})
    monkeypatch.setattr(provider, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: config))
    result = json.loads(provider.web_search_tool.invoke({"query": "public delayed candidate"}))
    assert ddgs_engine.calls == 1
    assert result["status"] == "error" and result["reason_code"] == "provider_timeout"
    assert result["code"] == "search_failed" and result["results"] == []


@pytest.mark.asyncio
async def test_timeout_cooldown_survives_restore_and_does_not_spend_search_budget(ddgs_engine, monkeypatch):
    ddgs_engine.failure = TimeoutError("connection timed out")
    now = [1_800_000_000.0]
    monkeypatch.setattr("app.ndt.integrations.time.time", lambda: now[0])
    run = ResearchRun(ResearchBudgetConfig())
    access = LeadWebAccess([provider.web_search_tool], run, owner="owner", thread_id="thread", project_id="", assignment="Public facts")
    first = json.loads(await access.call("web_search", {"query": "public example"}))
    assert first["reason_code"] == "provider_timeout"
    assert ddgs_engine.calls == run.used["web_search"] == 1
    restored = ResearchRun.restore(run.config, run.export_state())
    again = LeadWebAccess([provider.web_search_tool], restored, owner="owner", thread_id="thread", project_id="", assignment="Public facts")
    results = await asyncio.gather(*(again.call("web_search", {"query": query})
                                    for query in ("public example", "example public", "another public query")))
    assert all(json.loads(result)["code"] == "provider_cooldown" for result in results)
    assert ddgs_engine.calls == restored.used["web_search"] == 1
    now[0] += 60
    result = json.loads(await again.call("web_search", {"query": "public example"}))
    assert result["reason_code"] == "provider_timeout"
    assert ddgs_engine.calls == restored.used["web_search"] == 2


@pytest.mark.asyncio
async def test_legacy_timeout_result_still_cools_without_new_reason(monkeypatch):
    from langchain_core.tools import StructuredTool

    calls = []

    def search(query: str):
        calls.append(query)
        return {"status": "error", "code": "search_failed", "error_type": "TimeoutException", "error": "failed", "results": []}

    run = ResearchRun(ResearchBudgetConfig())
    access = LeadWebAccess([StructuredTool.from_function(search, name="web_search", description="Search")], run,
                          owner="owner", thread_id="thread", project_id="", assignment="Public facts")
    await access.call("web_search", {"query": "first"})
    result = json.loads(await access.call("web_search", {"query": "second"}))
    assert result["code"] == "provider_cooldown" and len(calls) == run.used["web_search"] == 1


@pytest.mark.asyncio
async def test_requests_already_inflight_finish_and_are_counted_before_cooldown(ddgs_engine):
    ddgs_engine.failure = TimeoutError("connection timed out")
    ddgs_engine.barrier = threading.Barrier(2)
    run = ResearchRun(ResearchBudgetConfig())
    access = LeadWebAccess([provider.web_search_tool], run, owner="owner", thread_id="thread", project_id="", assignment="Public facts")
    results = await asyncio.gather(access.call("web_search", {"query": "first"}), access.call("web_search", {"query": "second"}))
    assert all(json.loads(result)["reason_code"] == "provider_timeout" for result in results)
    assert ddgs_engine.calls == run.used["web_search"] == 2
    third = json.loads(await access.call("web_search", {"query": "third"}))
    assert third["code"] == "provider_cooldown" and run.used["web_search"] == 2
    assert access.batch.inflight == 0
