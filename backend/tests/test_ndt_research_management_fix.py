"""Offline current-evidence and durable request-budget regressions."""
import asyncio
import copy
import hashlib
import subprocess
import sys
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from pydantic import Field
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_ndt_orchestration import config as app_config
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import agent
from app.ndt.approval_store import ApprovalStore
from app.ndt.approvals import ApprovalRuntime
from app.ndt.research import ResearchRun
from deerflow.config.agents_config import AgentConfig
from deerflow.config.subagents_config import ResearchBudgetConfig


class PersistedModel(CaptureModel):
    observe: Any = Field(default=None)

    async def _agenerate(self, messages, **kwargs):
        await self.observe()
        return self._generate(messages, **kwargs)


def test_real_parent_worker_reserves_budget_before_provider_entry(ndt, tmp_path, monkeypatch):
    async def run():
        cfg = app_config()
        cfg.database.backend = "sqlite"
        cfg.subagents.approvals.enabled = True
        monkeypatch.setenv("AGENT_BASE_DB_PATH", str(tmp_path / "workers.db"))
        store = ApprovalStore(ndt.sf, owner=ndt.owner, thread_id="budget-parent", project_id="", run_id="budget-run")
        control = ApprovalRuntime(store, config={"context": {"thread_id": store.thread_id, "project_id": ""}}, app_config=cfg)
        await control.initialize()
        observed = []

        async def verify_saved(kind):
            saved = await control.on_owner_loop(store.snapshot)
            ledger = saved["runtime"]["research"]
            restored = ResearchRun.restore(cfg.subagents.research, ledger)
            if kind == "model":
                assert ledger["model_calls"] == control.research.model_calls > 0
                assert restored.model_calls == control.research.model_calls
            else:
                assert ledger["used"][kind] == control.research.used[kind] == 1
                assert restored.used[kind] == 1
            observed.append(kind)

        url = "https://example.com/status"
        body = "The standard is currently valid."

        async def search(query: str):
            """Search a synthetic public source."""
            await verify_saved("web_search")
            return {"status": "ok", "results": [{"url": url, "title": "status"}]}

        async def fetch(url: str):
            """Read the synthetic public source."""
            await verify_saved("web_fetch")
            return body

        tools = [StructuredTool.from_function(coroutine=search, name="web_search"),
                 StructuredTool.from_function(coroutine=fetch, name="web_fetch")]
        digest = hashlib.sha256(body.encode()).hexdigest()
        evidence_id = hashlib.sha256((url + digest).encode()).hexdigest()[:24]
        worker = PersistedModel(observe=lambda: verify_saved("model"), responses=[
            AIMessage(content="", tool_calls=[{"name": "web_search", "args": {"query": "standard status"}, "id": "search"}]),
            AIMessage(content="", tool_calls=[{"name": "web_fetch", "args": {"url": url}, "id": "fetch"}]),
            AIMessage(content="", tool_calls=[{"name": "research_progress", "args": {"outcome": "complete", "summary": "status found",
                      "claims": [{"goal_id": "g1", "evidence_id": evidence_id, "quote": body}]}, "id": "progress"}]),
        ])
        _, executor = real_delegate(ndt, monkeypatch, worker, integrations=tools)
        parent = PersistedModel(observe=lambda: verify_saved("model"), responses=[
            AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "delegate_temporary", "role": "researcher",
                      "task": "Check current standard status", "tools": ["web_search", "web_fetch"]}}, "id": "delegate"}]),
            AIMessage(content="await review"),
        ])
        monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
        monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: parent)
        monkeypatch.setattr("deerflow.agents.runtime.create_chat_model",
                            lambda **kwargs: CaptureModel(responses=[AIMessage(content="offline summary")]))
        monkeypatch.setattr(agent, "load_agent_config", lambda *args, **kwargs: AgentConfig(name="ndt"))
        monkeypatch.setattr(agent, "external_tools", lambda _: tools)
        monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: worker)
        graph = agent.make_ndt_agent({"context": {"thread_id": store.thread_id, "project_id": "",
                                     "ndt_web_search_enabled": True, "__ndt_approval_runtime": control}}, app_config=cfg)
        await graph.ainvoke({"messages": [HumanMessage(content="Check current standard status")]},
                           {"configurable": {"thread_id": store.thread_id}, "recursion_limit": 512})
        assert observed.count("model") >= 4
        assert observed.count("web_search") == observed.count("web_fetch") == 1

    asyncio.run(run())


def test_superseded_worker_cannot_renew_or_restore_an_old_batch():
    run = ResearchRun(ResearchBudgetConfig())
    scope = ("owner", "thread", "", "expert", "reader", ("web_fetch",), True)
    params = {"binding": scope, "goals": ["Verify the public notice"], "assignment": "Verify the public notice",
              "limits": {"web_fetch": 1}}
    first = run.begin(research_id=None, **params)
    first.close()
    saved = first.export_state()
    current = run.begin(research_id=first.task.research_id, **params)
    assert not first.renew()
    assert current.task.active and current.task.batches == 2 and run.reserved["web_fetch"] == 1
    current.close()
    with pytest.raises(PermissionError, match="superseded"):
        run.restore_batch(saved)
    assert run.reserved["web_fetch"] == 0


def test_updated_source_replaces_current_facts_without_erasing_history(monkeypatch):
    monkeypatch.setattr("app.ndt.research.time.time", lambda: 1_750_000_000.0)
    async def run():
        research = ResearchRun(ResearchBudgetConfig())
        batch = research.begin(research_id=None, binding=("owner",), goals=["current status", "publisher"], assignment="check", limits={"web_fetch": 5})
        old_body = "The standard is currently valid."
        new_body = "The standard has now been withdrawn."
        other_body = "The publisher is the standards authority."
        old_id = batch.source("https://example.com/status", old_body)
        other_id = batch.source("https://example.com/publisher", other_body)

        async def submit_and_review(current, status_id, status_body):
            result = await current.progress_tool().ainvoke({"outcome": "complete", "summary": "checked", "claims": [
                {"goal_id": "g1", "evidence_id": status_id, "quote": status_body},
                {"goal_id": "g2", "evidence_id": other_id, "quote": other_body}]})
            assert result["status"] == "recorded"
            current.close()
            result = await research.review_tool().ainvoke({"reviews": [{"research_id": current.task.research_id, "batch": current.task.batches,
                "decisions": [{"claim_index": index, "verdict": "supported", "statement": body, "source_kind": "catalog_record",
                               "support_level": "metadata", "reason": "visible field"} for index, body in enumerate([status_body, other_body])]}]})
            assert result["status"] == "recorded"

        await submit_and_review(batch, old_id, old_body)
        old_review = copy.deepcopy(batch.task.review)
        assert batch.renew()
        assert len(research.delivery_evidence()[0]["supported"]) == 2
        new_id = batch.source("https://example.com/status?utm_source=refresh", new_body)
        assert [item["statement"] for item in research.delivery_evidence()[0]["supported"]] == [other_body]
        assert old_body not in research.unreviewed_delivery()
        assert batch.task.review_history == [old_review]
        assert old_id in batch.task.evidence and new_id in batch.task.evidence
        await submit_and_review(batch, new_id, new_body)
        statements = [item["statement"] for item in research.delivery_evidence()[0]["supported"]]
        assert statements == [other_body, new_body]
        restored = ResearchRun.restore(research.config, research.export_state())
        assert restored.delivery_evidence() == research.delivery_evidence()
        assert restored.tasks[batch.task.research_id].review_history == [old_review]
        # A later read restoring the original body is still the newest version.
        assert batch.renew()
        batch.source("https://example.com/status", old_body)
        assert new_body not in [item["statement"] for item in research.delivery_evidence()[0]["supported"]]
        restored = ResearchRun.restore(research.config, research.export_state())
        assert restored.delivery_evidence() == research.delivery_evidence()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["model", "web_search", "web_fetch"])
def test_hard_process_exit_preserves_request_consumption(tmp_path, kind):
    probe = Path(__file__).resolve().parents[2] / ".tools/ndt-tool-management-fix-20261008/research_budget_crash_probe.py"
    db_path = tmp_path / "crash.db"
    result = subprocess.run([sys.executable, str(probe), str(db_path), kind], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=25)
    assert result.returncode == 73, result.stderr

    async def verify():
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        try:
            store = ApprovalStore(async_sessionmaker(engine, expire_on_commit=False), owner="crash-owner", thread_id="crash-thread", project_id="", run_id="crash-run")
            snapshot = await store.snapshot()
            restored = ResearchRun.restore(ResearchBudgetConfig(), snapshot["runtime"]["research"])
            assert restored.model_calls == 1
            if kind != "model":
                assert restored.used[kind] == 1
        finally:
            await engine.dispose()

    asyncio.run(verify())
