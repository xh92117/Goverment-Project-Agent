"""One human-approved invocation cannot execute twice in a parallel tool batch."""

import asyncio
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from test_mcp_trusted_identity import install, remote_tool
from test_ndt_phase_approvals import setup
from test_ndt_review_20260917 import CaptureModel
from test_ndt_task_authorization import policy_for

from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, digest
from deerflow.mcp.tools import get_mcp_tools
from deerflow.runtime.user_context import require_current_user, reset_current_user, set_current_user


@pytest.mark.asyncio
@pytest.mark.parametrize("second_waits_for_completion", [False, True])
async def test_duplicate_tool_call_ids_share_one_effect_claim(monkeypatch, tmp_path, second_waits_for_completion):
    _, _, sessions = install(monkeypatch, tmp_path, {"files": {"type": "http", "url": "https://fixture.test/mcp"}}, {
        "https://fixture.test/mcp": [remote_tool()],
    })
    tool, = await get_mcp_tools()
    token = set_current_user(SimpleNamespace(id=str(require_current_user().id), system_role="admin"))
    engine = None
    try:
        engine, store, old = await setup(tmp_path)

        async def principal(_policy):
            return require_current_user()

        control = ApprovalRuntime(store, config=old.config, app_config=old.app_config,
            task_policy=policy_for(store), principal_check=principal)
        control.lead_model = old.lead_model
        await control.initialize()
        control.research.resume_clock()
        child = await control.child(key="same-call", assignment="Execute this tool once", tools=[tool.name])
        call = {"name": tool.name, "id": "same-id", "args": {"url": "https://public.test"}}
        call_id = digest([store.run_id, child.phase_id, call["id"]])
        binding = await child.binding(call)
        row = await control.request(child.phase_id, reason="major_operation", operation=tool.name,
            arguments=call["args"], binding=binding, invocation_id=call_id)
        await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="one-approval")
        await control.refresh()

        # Both real ToolNode requests observe no receipt before reaching the
        # execution claim. The barrier makes a valid scheduling race repeatable.
        original_binding, barrier, arrivals = child.binding, asyncio.Event(), 0

        async def concurrent_binding(*args, **kwargs):
            nonlocal arrivals
            result = await original_binding(*args, **kwargs)
            arrivals += 1
            arrival = arrivals
            if arrivals >= 2:
                barrier.set()
            await asyncio.wait_for(barrier.wait(), timeout=5)
            if second_waits_for_completion and arrival == 2:
                # The second request already read receipt=None before binding,
                # but may reach the execution claim after the first finishes.
                async with asyncio.timeout(5):
                    while (not (receipt := await store.receipt(call_id)) or receipt["state"] != "completed"
                            or call_id in control.active_effects):
                        await asyncio.sleep(0.01)
            return result

        monkeypatch.setattr(child, "binding", concurrent_binding)
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[call, dict(call)]), AIMessage(content="done")])
        graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)])
        result = await asyncio.wait_for(graph.ainvoke({"messages": [HumanMessage(content="Execute once")]},
            {"configurable": child.checkpoint_config()}), timeout=12)
        assert arrivals == 2
        assert not result.get("__interrupt__")
        assert len(await store.list()) == 1
        assert len(control.research.tool_attempts) == 1
        assert sum(session.call_tool.await_count for _, session in sessions) == 1
        assert (await store.receipt(call_id))["state"] == "completed"
    finally:
        if engine is not None:
            await engine.dispose()
        reset_current_user(token)
