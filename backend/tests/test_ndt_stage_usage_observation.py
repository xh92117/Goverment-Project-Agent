"""Historical stage peaks are observed without changing admission or grants."""

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_ndt_phase_approvals import setup
from test_ndt_review_20260917 import CaptureModel

from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, checkpoint_resume_input

PEAK = "stage_tool_calls_peak"


def test_actual_stage_renewal_preserves_larger_prior_peak_through_sqlite_reload(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            control.app_config.subagents.approvals.max_tool_calls_per_phase = 2
            effects = []
            async def search(query: str):
                """Read an isolated synthetic source."""
                effects.append(query)
                return {"status": "ok", "results": [{"title": query}]}
            tool = StructuredTool.from_function(coroutine=search, name="web_search")
            child = await control.child(key="reader", assignment="Read three synthetic sources", tools=[tool.name])
            model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{
                "name": tool.name, "args": {"query": query}, "id": query}]) for query in ["first", "second", "third"]]
                + [AIMessage(content="done")])
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
                graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                config = {"configurable": child.checkpoint_config()}
                paused = await graph.ainvoke({"messages": [HumanMessage(content="Read the sources")]}, config)
                assert paused.get("__interrupt__") and effects == ["first", "second"]
                decision = control.pending()[0]
                await store.decide(decision["approval_id"], revision=decision["revision"], option_id="phase", idempotency_key="next-stage")
                await control.refresh()
                finished = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not finished.get("__interrupt__") and effects == ["first", "second", "third"]
            assert child.info["stage"] == 2 and child.info["stage_tool_calls"] == 1 and child.info["tool_calls"] == 3
            snapshot = await store.snapshot()
            assert snapshot["runtime"]["children"][child.phase_id][PEAK] == 2
            restored = ApprovalRuntime(store, config=snapshot["config"], app_config=control.app_config, saved=snapshot["runtime"])
            resumed_child = await restored.child(key="reader", assignment="Read three synthetic sources", tools=[tool.name])
            middleware = ApprovalMiddleware(restored, child=resumed_child)
            assert resumed_child.info[PEAK] == 2 and resumed_child.info["stage_tool_calls"] == 1
            assert middleware._reserve_tool_slot()
            assert not middleware._reserve_tool_slot()
            await restored.persist()
            persisted = (await store.snapshot())["runtime"]["children"][child.phase_id]
            assert persisted[PEAK] == persisted["stage_tool_calls"] == 2 and persisted["tool_calls"] == 4
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("lead", [False, True])
@pytest.mark.parametrize("lease", [None, 1, 0])
def test_parallel_reservations_observe_only_admitted_slots_and_survive_save(tmp_path, lead, lease):
    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            control.app_config.subagents.approvals.max_tool_calls_per_phase = 3
            child = None if lead else await control.child(key="parallel", assignment="Read bounded sources", tools=["web_search"])
            middleware = ApprovalMiddleware(control, child=child)
            info = middleware.phase_info()
            assert info[PEAK] == 0
            info["lease_calls"] = lease
            with ThreadPoolExecutor(max_workers=8) as pool:
                admitted = list(pool.map(lambda _: middleware._reserve_tool_slot(), range(40)))
            expected = 3 if lease is None else lease
            assert sum(admitted) == expected
            assert info[PEAK] == info["stage_tool_calls"] == info.get("tool_calls", 0) == expected
            assert not middleware._reserve_tool_slot()
            await control.persist()
            saved = (await store.snapshot())["runtime"]
            persisted = saved["lead"] if lead else saved["children"][child.phase_id]
            assert persisted[PEAK] == expected
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("lead", [False, True])
@pytest.mark.parametrize("historical_peak", ["missing", None])
def test_historical_unknown_peak_is_not_backfilled_by_restore_or_renewal(tmp_path, lead, historical_peak):
    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            control.app_config.subagents.approvals.max_tool_calls_per_phase = 3
            child = None if lead else await control.child(key="historical", assignment="Read known sources", tools=["web_search"])
            middleware = ApprovalMiddleware(control, child=child)
            info = middleware.phase_info()
            for _ in range(3):
                assert middleware._reserve_tool_slot()
            if historical_peak == "missing":
                info.pop(PEAK, None)
            else:
                info[PEAK] = historical_peak
            await control.persist()
            saved = await store.snapshot()
            restored = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
            restored_child = None if lead else await restored.child(key="historical", assignment="Read known sources", tools=["web_search"])
            resumed = ApprovalMiddleware(restored, child=restored_child)
            proposal = await resumed._stage_proposal("phase_budget", internal=True)
            assert proposal is not None
            assert await restored._apply_stage(proposal, "phase", restored_child, "historical-renewal")
            assert resumed.phase_info()["stage"] == 2 and resumed.phase_info()["stage_tool_calls"] == 0
            assert resumed._reserve_tool_slot()
            await restored.persist()
            snapshot = (await store.snapshot())["runtime"]
            persisted = snapshot["lead"] if lead else snapshot["children"][restored_child.phase_id]
            assert persisted.get(PEAK) is None
            assert (PEAK in persisted) == (historical_peak is None)
            assert persisted["stage_tool_calls"] == 1 and persisted["tool_calls"] == 4
        finally:
            await engine.dispose()
    asyncio.run(run())
