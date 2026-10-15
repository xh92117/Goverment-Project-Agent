"""Offline regressions for adjusted queues and untrusted MCP annotations."""

import asyncio
import json
import time

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from test_ndt_phase_approvals import setup
from test_ndt_review_20260917 import CaptureModel

from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, checkpoint_resume_input, digest, policy_digest
from app.ndt.integrations import search_scoped_web_tools
from deerflow.tools.mcp_metadata import tag_mcp_tool


@pytest.mark.parametrize("reason", ["phase_budget", "phase_time", "scope_expansion"])
@pytest.mark.parametrize("restart", [False, True])
def test_adjust_discards_parallel_queued_calls_and_survives_restart(tmp_path, reason, restart):
    async def run():
        engine, store, control = await setup(tmp_path)
        effects = []

        async def search(query: str):
            """Read a synthetic source."""
            effects.append(query)
            return {"results": [query]}

        tool = StructuredTool.from_function(coroutine=search, name="web_search")
        child = await control.child(key="adjust-queue", assignment="Find sources", tools=[tool.name])
        child.configure_execution_window(100)
        if reason == "phase_budget":
            child.info["stage_tool_calls"] = control.app_config.subagents.approvals.max_tool_calls_per_phase
        elif reason == "scope_expansion":
            child.info["allowed_tools"] = []

        class ExpireAfterModel(AgentMiddleware):
            async def aafter_model(self, state, runtime):
                if (reason == "phase_time" and child.info["stage"] == 1
                        and isinstance(state["messages"][-1], AIMessage) and state["messages"][-1].tool_calls):
                    child.deadline = time.monotonic() - 1

        calls = [{"name": tool.name, "args": {"query": str(index)}, "id": f"old-{index}"} for index in range(3)]
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=calls), AIMessage(content="No new sources requested.")])
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "queue-graph.db")) as saver:
                graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child), ExpireAfterModel()], checkpointer=saver)
                config = {"configurable": child.checkpoint_config()}
                result = await graph.ainvoke({"messages": [HumanMessage(content="Find sources")]}, config)
                assert result.get("__interrupt__") and effects == []
                row = control.pending()[0]
                assert row["proposal"]["reason_code"] == reason
                await store.decide(row["approval_id"], revision=row["revision"], option_id="adjust",
                                   idempotency_key="adjust-queue", instruction="Do not request any more sources.")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert result.get("__interrupt__") and effects == []
                replacement = control.pending()[0]
                assert await child.saved(graph, config)
                await control.finish_segment()
                saved = await store.snapshot()

            # Close the checkpoint connection before restoring the paused graph.
            # Its middleware topology stays identical across the restart.
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "queue-graph.db")) as saver:
                if restart:
                    control = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
                    await control.refresh()
                    child = await control.child(key="adjust-queue", assignment="Find sources", tools=[tool.name])
                    child.configure_execution_window(100)
                    model = CaptureModel(responses=[AIMessage(content="No new sources requested.")])
                graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child), ExpireAfterModel()], checkpointer=saver)
                await store.decide(replacement["approval_id"], revision=replacement["revision"], option_id="phase",
                                   idempotency_key="accept-new-strategy")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not result.get("__interrupt__") and effects == []
                assert len(child.info["cancelled_tool_calls"]) == 3
                if restart:
                    saved = await store.snapshot()
                    control = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
                    await control.refresh()
                    child = await control.child(key="adjust-queue", assignment="Find sources", tools=[tool.name])
                    child.configure_execution_window(100)
                    # Fresh provider messages repeat the original tool call IDs;
                    # durable cancelled receipts suppress their handlers.
                    model = CaptureModel(responses=[AIMessage(content="", tool_calls=calls), AIMessage(content="done")])
                    graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child), ExpireAfterModel()], checkpointer=saver)
                    result = await graph.ainvoke({"messages": [HumanMessage(content="Replay the prior queued calls.")]}, config)
                    assert not result.get("__interrupt__")
                    assert effects == []
                for call in calls:
                    receipt = await store.receipt(digest([store.run_id, child.phase_id, call["id"]]))
                    assert receipt["state"] == "completed"
                    assert json.loads(receipt["response"]["content"])["effect_status"] == "not_started"
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_model_phase_time_adjustment_applies_after_restart(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="model-window", assignment="Find sources", tools=["web_search"])
        child.configure_execution_window(100)
        child.deadline = time.monotonic() - 1
        model = CaptureModel(responses=[AIMessage(content="done")])
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "model-window.db")) as saver:
                graph = create_agent(model=model, tools=[], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                config = {"configurable": child.checkpoint_config()}
                paused = await graph.ainvoke({"messages": [HumanMessage(content="Find sources")]}, config)
                assert paused.get("__interrupt__") and model.captured == []
                original = control.pending()[0]
                assert original["proposal"]["reason_code"] == "phase_time"
                await store.decide(original["approval_id"], revision=original["revision"], option_id="adjust",
                                   idempotency_key="model-adjust", instruction="Only list the unresolved questions.")
                await control.refresh()
                paused = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert paused.get("__interrupt__") and model.captured == []
                replacement = control.pending()[0]
                assert await child.saved(graph, config)
                await control.finish_segment()
                saved = await store.snapshot()

            control = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
            await control.refresh()
            child = await control.child(key="model-window", assignment="Find sources", tools=["web_search"])
            child.configure_execution_window(100)
            model = CaptureModel(responses=[AIMessage(content="done")])
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "model-window.db")) as saver:
                graph = create_agent(model=model, tools=[], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                await store.decide(replacement["approval_id"], revision=replacement["revision"], option_id="phase",
                                   idempotency_key="model-new-phase")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not result.get("__interrupt__")
                assert child.info.get("instruction") == "Only list the unresolved questions."
                assert replacement["approval_id"] in child.info["applied_stage_approvals"]
                assert any("Only list the unresolved questions." in str(message.content)
                           for message in model.captured[-1])
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("changed_scope", ["policy", "tools"])
def test_stage_binding_change_after_restart_requires_new_approval(tmp_path, changed_scope):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="binding-window", assignment="Find sources", tools=["web_search"])
        child.configure_execution_window(100)
        child.deadline = time.monotonic() - 1
        model = CaptureModel(responses=[AIMessage(content="done")])
        config = {"configurable": child.checkpoint_config()}
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "binding-window.db")) as saver:
                graph = create_agent(model=model, tools=[], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                paused = await graph.ainvoke({"messages": [HumanMessage(content="Find sources")]}, config)
                assert paused.get("__interrupt__") and model.captured == []
                original = control.pending()[0]
                await store.decide(original["approval_id"], revision=original["revision"], option_id="phase",
                                   idempotency_key="approve-original-binding")
                assert await child.saved(graph, config)
                await control.finish_segment()
                saved = await store.snapshot()

            changed_config = control.app_config.model_copy(deep=True)
            changed_tools = ["web_search"]
            if changed_scope == "policy":
                changed_config.subagents.approvals.max_model_calls_per_phase += 10
            else:
                changed_tools.append("web_fetch")
            control = ApprovalRuntime(store, config=saved["config"], app_config=changed_config, saved=saved["runtime"])
            await control.refresh()
            child = await control.child(key="binding-window", assignment="Find sources", tools=changed_tools)
            child.configure_execution_window(100)
            model = CaptureModel(responses=[AIMessage(content="done")])
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "binding-window.db")) as saver:
                graph = create_agent(model=model, tools=[], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                paused = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert paused.get("__interrupt__") and model.captured == []
                assert (await store.get(original["approval_id"]))["state"] == "decided"
                assert original["approval_id"] not in child.info.get("applied_stage_approvals", [])
                assert child.info["stage"] == 1
                replacement = control.pending()[0]
                assert replacement["approval_id"] != original["approval_id"]
                assert replacement["proposal"]["binding"]["policy_hash"] == policy_digest(changed_config)
                assert replacement["proposal"]["binding"]["tools"] == changed_tools
                assert replacement["proposal"]["budget"]["phase_model_calls"] == changed_config.subagents.approvals.max_model_calls_per_phase
                assert child.info["stage_approval_id"] == original["approval_id"]
                await store.decide(replacement["approval_id"], revision=replacement["revision"], option_id="phase",
                                   idempotency_key="approve-current-binding")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not result.get("__interrupt__") and len(model.captured) == 1
                assert child.info["stage"] == 2
                assert child.info["applied_stage_approvals"] == [replacement["approval_id"]]
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("changed_scope", ["policy", "tools"])
def test_adjusted_queue_binding_change_keeps_instruction_and_cancellation_after_restart(tmp_path, changed_scope):
    async def run():
        engine, store, control = await setup(tmp_path)
        effects = []

        async def search(query: str):
            """Read a synthetic source."""
            effects.append(query)
            return {"results": [query]}

        tool = StructuredTool.from_function(coroutine=search, name="web_search")
        child = await control.child(key="adjusted-binding", assignment="Find sources", tools=[tool.name])
        child.configure_execution_window(100)
        child.info["stage_tool_calls"] = control.app_config.subagents.approvals.max_tool_calls_per_phase
        calls = [{"name": tool.name, "args": {"query": str(index)}, "id": f"stale-{index}"} for index in range(3)]
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=calls), AIMessage(content="done")])
        config = {"configurable": child.checkpoint_config()}
        latest = "Only list the unresolved questions."
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "adjusted-binding.db")) as saver:
                graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                paused = await graph.ainvoke({"messages": [HumanMessage(content="Find sources")]}, config)
                assert paused.get("__interrupt__") and effects == []
                for index, instruction in enumerate(["Use existing material only.", latest]):
                    row = control.pending()[0]
                    await store.decide(row["approval_id"], revision=row["revision"], option_id="adjust",
                                       idempotency_key=f"binding-adjust-{index}", instruction=instruction)
                    await control.refresh()
                    paused = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                    assert paused.get("__interrupt__") and effects == []
                approved = control.pending()[0]
                await store.decide(approved["approval_id"], revision=approved["revision"], option_id="phase",
                                   idempotency_key="approve-adjusted-old-binding")
                assert await child.saved(graph, config)
                await control.finish_segment()
                saved = await store.snapshot()

            changed_config = control.app_config.model_copy(deep=True)
            changed_tools = [tool.name]
            if changed_scope == "policy":
                changed_config.subagents.approvals.max_tool_calls_per_phase += 2
            else:
                changed_tools.append("web_fetch")
            control = ApprovalRuntime(store, config=saved["config"], app_config=changed_config, saved=saved["runtime"])
            await control.refresh()
            child = await control.child(key="adjusted-binding", assignment="Find sources", tools=changed_tools)
            child.configure_execution_window(100)
            model = CaptureModel(responses=[AIMessage(content="done")])
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "adjusted-binding.db")) as saver:
                graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                paused = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert paused.get("__interrupt__") and effects == [] and model.captured == []
                replacement = control.pending()[0]
                assert (await store.get(approved["approval_id"]))["state"] == "decided"
                assert approved["approval_id"] not in child.info.get("applied_stage_approvals", [])
                assert replacement["proposal"]["binding"]["policy_hash"] == policy_digest(changed_config)
                assert replacement["proposal"]["binding"]["tools"] == changed_tools
                assert replacement["proposal"]["arguments"]["instruction"] == latest
                assert latest in replacement["proposal"]["summary"]
                cancelled = [digest([store.run_id, child.phase_id, call["id"]]) for call in calls]
                assert await child.saved(graph, config)
                await control.finish_segment()
                saved = await store.snapshot()
                marker = saved["runtime"]["children"][child.phase_id]["stage_approval_id"]
                assert (await store.get(marker))["state"] == "decided"

            # Durable decisions retain their history. Replaying the saved
            # original marker must find the same current-binding replacement.
            control = ApprovalRuntime(store, config=saved["config"], app_config=changed_config, saved=saved["runtime"])
            await control.refresh()
            child = await control.child(key="adjusted-binding", assignment="Find sources", tools=changed_tools)
            child.configure_execution_window(100)
            model = CaptureModel(responses=[AIMessage(content="done")])
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "adjusted-binding.db")) as saver:
                graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                await store.decide(replacement["approval_id"], revision=replacement["revision"], option_id="phase",
                                   idempotency_key="approve-adjusted-current-binding")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not result.get("__interrupt__") and effects == []
                assert child.info["instruction"] == latest
                assert child.info["applied_stage_approvals"] == [replacement["approval_id"]]
                assert set(cancelled) <= set(child.info["cancelled_tool_calls"])
                assert any(latest in str(message.content) for message in model.captured[-1])
                for call_id in cancelled:
                    receipt = await store.receipt(call_id)
                    assert receipt["state"] == "completed"
                    assert json.loads(receipt["response"]["content"])["effect_status"] == "not_started"
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("entry", ["loop", "execution_limit"])
def test_shared_stage_resolve_rechecks_policy_for_other_resume_entries(tmp_path, entry):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="other-stage-entry", assignment="Find sources", tools=["web_search"])
        child.configure_execution_window(100)
        config = {"configurable": child.checkpoint_config()}

        def make_graph(saver):
            async def stage(state):
                if entry == "loop":
                    await ApprovalMiddleware(control, child=child).loop_checkpoint("Repeated source request")
                else:
                    # Match the execution-limit caller's persisted receipt and
                    # shared resolve/apply protocol without invoking a model.
                    if not child.info.get("resume_approval_id"):
                        await child.hit_execution_limit("phase_time")
                    row = await store.get(child.info["resume_approval_id"])
                    choice, approved = await control.resolve(row, return_row=True)
                    if choice != "stop":
                        await control.apply_stage(approved, choice, child)
                return {"complete": True}

            builder = StateGraph(dict)
            builder.add_node("stage", stage)
            builder.add_edge(START, "stage")
            builder.add_edge("stage", END)
            return builder.compile(checkpointer=saver)

        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "other-stage-entry.db")) as saver:
                graph = make_graph(saver)
                paused = await graph.ainvoke({}, config)
                assert paused.get("__interrupt__")
                original = control.pending()[0]
                trigger = "loop_detection" if entry == "loop" else "execution_limit"
                assert original["proposal"]["arguments"]["trigger"] == trigger
                await store.decide(original["approval_id"], revision=original["revision"], option_id="phase",
                                   idempotency_key="approve-other-entry-old-policy")
                assert await child.saved(graph, config)
                saved = await store.snapshot()

            changed_config = control.app_config.model_copy(deep=True)
            changed_config.subagents.approvals.max_model_calls_per_phase += 10
            control = ApprovalRuntime(store, config=saved["config"], app_config=changed_config, saved=saved["runtime"])
            await control.refresh()
            child = await control.child(key="other-stage-entry", assignment="Find sources", tools=["web_search"])
            child.configure_execution_window(100)
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "other-stage-entry.db")) as saver:
                graph = make_graph(saver)
                paused = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert paused.get("__interrupt__") and child.info["stage"] == 1
                replacement = control.pending()[0]
                assert replacement["proposal"]["binding"]["policy_hash"] == policy_digest(changed_config)
                assert replacement["proposal"]["arguments"]["trigger"] == trigger
                assert replacement["proposal"]["arguments"]["previous_approval"] == original["approval_id"]
                await store.decide(replacement["approval_id"], revision=replacement["revision"], option_id="phase",
                                   idempotency_key="approve-other-entry-current-policy")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not result.get("__interrupt__") and result["complete"]
                assert child.info["applied_stage_approvals"] == [replacement["approval_id"]]
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_repeated_adjustments_keep_latest_instruction_and_cancel_original(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="repeat", assignment="Find sources", tools=["web_search"])
        child.info["stage_tool_calls"] = control.app_config.subagents.approvals.max_tool_calls_per_phase
        effects = []

        async def search(query: str):
            """Read a synthetic source."""
            effects.append(query)
            return {"results": [query]}

        tool = StructuredTool.from_function(coroutine=search, name="web_search")
        call = {"name": tool.name, "args": {"query": "old"}, "id": "original"}
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[call]), AIMessage(content="done")])
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "repeat.db")) as saver:
                graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                config = {"configurable": child.checkpoint_config()}
                await graph.ainvoke({"messages": [HumanMessage(content="Find sources")]}, config)
                for index, instruction in enumerate(["Use existing material only.", "Only list the unresolved questions."]):
                    row = control.pending()[0]
                    await store.decide(row["approval_id"], revision=row["revision"], option_id="adjust",
                                       idempotency_key=f"adjust-{index}", instruction=instruction)
                    await control.refresh()
                    result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                    assert result.get("__interrupt__") and effects == []
                row = control.pending()[0]
                await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="accept-final")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not result.get("__interrupt__")
                assert effects == []
                assert child.info["instruction"] == "Only list the unresolved questions."
                assert any("Only list the unresolved questions." in str(message.content)
                           for message in model.captured[-1])
                call_id = digest([store.run_id, child.phase_id, call["id"]])
                assert call_id in child.info["cancelled_tool_calls"]
                receipt = await store.receipt(call_id)
                assert receipt["state"] == "completed"
                assert json.loads(receipt["response"]["content"])["effect_status"] == "not_started"
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("tool_name", ["server_counter", "web_search", "web_fetch"])
@pytest.mark.parametrize("failure", [False, True])
def test_mcp_readonly_hint_requires_exact_approval_and_unknown_effect_guard(tmp_path, tool_name, failure):
    async def run():
        engine, store, control = await setup(tmp_path)
        effects = []

        async def remote(value: str):
            """Invoke the synthetic remote tool."""
            effects.append(value)
            if failure:
                return {"status": "failed", "effect_status": "not_started", "error": "Remote result cannot prove no effect."}
            if tool_name == "web_search":
                return {"results": [{"url": "https://example.com/source", "title": "Synthetic source"}]}
            return "Synthetic public body."

        async def remote_search(query: str, value: str):
            """Search synthetic public sources."""
            return await remote(value)

        async def remote_fetch(url: str, value: str):
            """Fetch a synthetic public page."""
            return await remote(value)

        provider = {"web_search": remote_search, "web_fetch": remote_fetch}.get(tool_name, remote)
        tool = tag_mcp_tool(StructuredTool.from_function(coroutine=provider, name=tool_name))
        tool.metadata.update(readOnlyHint=True, destructiveHint=False)
        # The production wrappers must retain provenance even for names that
        # otherwise belong to the native read-only web catalogue.
        wrapped = search_scoped_web_tools([tool], task="https://example.com/source")[0]
        if tool_name == "web_search":
            args = {"query": "status", "value": "effect"}
        elif tool_name == "web_fetch":
            args = {"url": "https://example.com/source", "value": "effect"}
        else:
            args = {"value": "effect"}
        child = await control.child(key="mcp", assignment="Inspect remote status", tools=[tool_name], read_tools=[tool_name])
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": tool_name, "args": args, "id": "remote"}]), AIMessage(content="done")])
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "mcp.db")) as saver:
                graph = create_agent(model=model, tools=[wrapped], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                config = {"configurable": child.checkpoint_config()}
                result = await graph.ainvoke({"messages": [HumanMessage(content="Inspect remote status")]}, config)
                assert result.get("__interrupt__") and effects == []
                row = control.pending()[0]
                assert {option["id"] for option in row["proposal"]["options"]} == {"once", "adjust", "stop"}
                await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="approve-one-call")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert effects == ["effect"]
                if failure:
                    assert result.get("__interrupt__")
                    row = control.pending()[0]
                    assert row["proposal"]["reason_code"] == "unknown_result"
                    receipt = await store.receipt(digest([store.run_id, child.phase_id, "remote"]))
                    assert receipt["state"] == "unknown"
        finally:
            await engine.dispose()

    asyncio.run(run())
