import asyncio
import json

from langchain_core.tools import StructuredTool

from app.ndt.research import ResearchRun
from app.ndt.web_access import LeadWebAccess
from deerflow.config.subagents_config import ResearchBudgetConfig


def test_extension_is_bounded_task_scoped_and_durable():
    async def exercise():
        config = ResearchBudgetConfig(max_fetches=2)
        run = ResearchRun(config)
        scope = {"binding": ("owner", "thread"), "goals": ["Verify the pending field"],
                 "assignment": "Verify the pending field", "limits": {"web_fetch": 2}}
        batch = run.begin(research_id=None, **scope)
        action = {"research_id": batch.task.research_id, "batch": 1, "tool": "web_fetch", "extra_calls": 1,
                  "reason": "The index names the revised notice. Read its body to verify the outstanding field."}
        control = run.extension_tool()
        assert (await control.ainvoke(action))["status"] == "blocked"
        for _ in range(2):
            assert batch.take("web_fetch") is None
            batch.finish_call()
        await batch.progress_tool().ainvoke({"outcome": "needs_more", "summary": "Index only",
            "gaps": ["Field missing"], "next_strategy": "Read the revised notice"})
        batch.close()
        assert (await control.ainvoke({**action, "batch": 4}))["status"] == "blocked"
        assert (await control.ainvoke({**action, "extra_calls": 3}))["max_extra"] == 2
        decisions = await asyncio.gather(control.ainvoke(action), control.ainvoke(action))
        assert decisions[0] == decisions[1] and decisions[0]["status"] == "granted"
        assert (await control.ainvoke({**action, "extra_calls": 2}))["status"] == "blocked"
        recovered = ResearchRun.restore(config, run.export_state())
        recovered.resume_clock()
        assert (await recovered.extension_tool().ainvoke(action)) == decisions[0]
        other = recovered.begin(research_id=None, **scope)
        assert other.grant == {"web_fetch": 0}
        other.close()
        resumed = recovered.begin(research_id=batch.task.research_id, **scope)
        assert resumed.grant == {"web_fetch": 1}
        assert resumed.take("web_fetch") is None
        resumed.finish_call()
        assert resumed.take("web_fetch") == "batch_budget_exhausted"
        assert recovered.used["web_fetch"] == 3 and config.max_fetches == 2
        resumed.close()
        fresh = ResearchRun(config)
        assert fresh.tool_extensions == {} and fresh.limits["web_fetch"] == 2
    asyncio.run(exercise())


def test_worker_hands_off_instead_of_self_renewing_and_lead_can_choose_another_tool():
    async def exercise():
        reads = []

        async def fetch(url: str):
            reads.append(url)
            return "Public source without the requested field."

        url = "https://example.com/notice"
        source = StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="Read a notice")
        run = ResearchRun(ResearchBudgetConfig(max_fetches=1))
        worker = LeadWebAccess([source], run, owner="owner", thread_id="thread", project_id="", assignment=url, worker=True)
        await worker.tools[0].ainvoke({"url": url})
        await worker.progress(outcome="needs_more", summary="The field is missing.", next_strategy="Try the authorized index.")
        denied = json.loads(await worker.tools[0].ainvoke({"url": url, "refresh": True}))
        assert denied["reason"] == "lead_budget_decision_required" and denied["budget_handoff"]["web_fetch"]["max_extra"] == 1
        other = run.begin(research_id=None, binding=("owner", "thread"), goals=["Check the index"],
                          assignment="Check the index", limits={"web_search": 1})
        assert other.take("web_search") is None
        other.finish_call()
        other.close()
        assert len(reads) == 1 and run.used == {"web_search": 1, "web_fetch": 1} and not run.tool_extensions
    asyncio.run(exercise())


def test_cache_uses_the_last_observed_version_after_content_reverts():
    async def exercise():
        bodies = iter(["First public notice text.", "Revised public notice text.", "First public notice text."])

        async def fetch(url: str):
            return next(bodies)

        url = "https://example.com/notice"
        source = StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="Read a notice")
        run = ResearchRun(ResearchBudgetConfig())
        access = LeadWebAccess([source], run, owner="owner", thread_id="thread", project_id="", assignment=url)
        tool = access.tools[0]
        results = [json.loads(await tool.ainvoke({"url": url, "refresh": refresh})) for refresh in (False, True, True, False)]
        assert results[1]["evidence_id"] != results[0]["evidence_id"]
        assert results[-1]["evidence_id"] == results[2]["evidence_id"] == results[0]["evidence_id"]
        assert results[-1]["cached_in_research"] and run.used["web_fetch"] == 3
        access.batch.close()
    asyncio.run(exercise())


def test_same_body_read_with_other_options_preserves_the_first_readers_cache(monkeypatch):
    async def exercise():
        first = "Public notice with the original opening time."
        revised = "Public notice with the revised opening time."
        responses = iter([first, revised, first, first, revised])
        calls = []

        async def fetch(url: str, mode: str):
            calls.append(mode)
            return next(responses)

        url = "https://example.com/notice"
        source = StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="Read a notice")
        run = ResearchRun(ResearchBudgetConfig(fetch_cache_ttl_seconds=60))
        access = LeadWebAccess([source], run, owner="owner", thread_id="thread", project_id="", assignment=url)
        clock = [1000.0]
        monkeypatch.setattr("app.ndt.integrations.time.time", lambda: clock[0])

        async def read(mode, refresh=False):
            return json.loads(await access.tools[0].ainvoke({"url": url, "mode": mode, "refresh": refresh}))

        for refresh in (False, True, True):
            await read("full", refresh)
        clock[0] += 50
        short = await read("brief")
        full = await read("full")
        assert short["content"] == full["content"] == first
        assert full["cached_in_research"] and full["reader_args"] == {"mode": "full"}
        restored_task = ResearchRun.restore(run.config, run.export_state()).tasks[access.batch.task.research_id]
        saved = restored_task.cached_source(url, {"mode": "full"})
        assert saved["evidence_id"] == full["evidence_id"] and saved["fetched_at"] == full["fetched_at"]
        clock[0] += 20
        assert (await read("brief"))["cached_in_research"]
        assert (await read("full"))["content"] == revised
        assert calls == ["full", "full", "full", "brief", "full"]
        access.batch.close()
    asyncio.run(exercise())


def test_old_checkpoint_recovers_batch_policy_without_duplicating_reserved_reads():
    config = ResearchBudgetConfig(max_fetches=2)
    run = ResearchRun(config)
    scope = {"research_id": None, "binding": ("owner", "thread"), "goals": ["Get the notice"],
             "assignment": "Get the notice", "limits": {"web_fetch": 2}}
    first = run.begin(**scope)
    second = run.begin(**scope)
    assert first.grant["web_fetch"] == 2 and second.grant["web_fetch"] == 0
    first.close()
    checkpoint = run.export_state()
    saved = second.export_state()
    del saved["batch_limits"]
    for task in checkpoint["tasks"].values():
        task.pop("batch_limits", None)
        task.pop("exhausted_tools", None)
    restored = ResearchRun.restore(config, checkpoint)
    worker = restored.restore_batch(saved, limits=scope["limits"])
    assert worker.remaining["web_fetch"] == 0 and restored.reserved["web_fetch"] == 0
    worker.close()
    assert worker.renew() and worker.remaining["web_fetch"] == 2
    worker.close()
    assert restored.reserved["web_fetch"] == restored.used["web_fetch"] == 0
