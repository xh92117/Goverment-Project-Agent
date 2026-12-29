"""Offline regressions for adjusted queues and untrusted MCP annotations."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool, ToolException
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from mcp.types import CallToolResult, ImageContent, TextContent, Tool
from test_mcp_trusted_identity import install, remote_tool
from test_ndt_phase_approvals import approval_reviewer, setup
from test_ndt_review_20260917 import CaptureModel

from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, checkpoint_resume_input, digest, policy_digest
from app.ndt.integrations import _invoke_web_tool, search_scoped_web_tools
from deerflow.mcp.tools import get_mcp_tools
from deerflow.runtime.user_context import require_current_user, reset_current_user, set_current_user
from deerflow.tools.mcp_metadata import current_mcp_identity, tag_mcp_tool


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
                await control.finish_segment()
                saved = await store.snapshot()
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "queue-graph.db")) as saver:
                if restart:
                    control = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
                    await control.refresh()
                    child = await control.child(key="adjust-queue", assignment="Find sources", tools=[tool.name])
                    graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child), ExpireAfterModel()], checkpointer=saver)
                else:
                    await control.refresh()
                    graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child), ExpireAfterModel()], checkpointer=saver)
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not result.get("__interrupt__") and effects == [] and not control.pending()
                assert len(model.captured) == 1
                assert child.info["returned_to_lead"] == row["approval_id"] and "instruction" not in child.info
                assert control.state["lead_feedback"][row["approval_id"]]["feedback"] == "Do not request any more sources."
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
                await child.saved(graph, config)
                await control.finish_segment()
                saved = await store.snapshot()

            control = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
            await control.refresh()
            child = await control.child(key="model-window", assignment="Find sources", tools=["web_search"])
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "model-window.db")) as saver:
                graph = create_agent(model=model, tools=[], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not result.get("__interrupt__") and model.captured == []
                assert child.info["stage"] == 1
                assert control.state["lead_feedback"][original["approval_id"]]["feedback"] == "Only list the unresolved questions."
                assert "instruction" not in child.info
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
            control.lead_model = approval_reviewer()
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
                row = control.pending()[0]
                await store.decide(row["approval_id"], revision=row["revision"], option_id="adjust",
                                   idempotency_key="binding-adjust", instruction=latest)
                await control.finish_segment()
                saved = await store.snapshot()

            changed_config = control.app_config.model_copy(deep=True)
            changed_tools = [tool.name]
            if changed_scope == "policy":
                changed_config.subagents.approvals.max_model_calls_per_phase += 10
            else:
                changed_tools.append("web_fetch")
            control = ApprovalRuntime(store, config=saved["config"], app_config=changed_config, saved=saved["runtime"])
            control.lead_model = approval_reviewer()
            await control.refresh()
            child = await control.child(key="adjusted-binding", assignment="Find sources", tools=changed_tools)
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "adjusted-binding.db")) as saver:
                graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not result.get("__interrupt__") and effects == []
                assert control.state["lead_feedback"][row["approval_id"]]["feedback"] == latest
                assert not control.pending() and not child.info.get("applied_stage_approvals")
                assert all(latest not in str(message) for message in model.captured)
                for call in calls:
                    receipt = await store.receipt(digest([store.run_id, child.phase_id, call["id"]]))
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
            control.lead_model = approval_reviewer()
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
        instructions = ["Use existing material only.", "Only list the unresolved questions."]
        requests = []
        try:
            for index, instruction in enumerate(instructions):
                child = await control.child(key=f"lead-dispatch-{index}", assignment=f"Investigate remaining step {index}", tools=[])
                row = await ApprovalMiddleware(control, child=child)._stage_proposal("no_result")
                requests.append(row)
                await store.decide(row["approval_id"], revision=row["revision"], option_id="adjust",
                                   idempotency_key=f"adjust-{index}", instruction=instruction)
                await control.refresh()
                assert await control.resolve(row) == "return_to_lead"
                assert "instruction" not in child.info and child.info["stage"] == 1
            assert len({row["phase_id"] for row in requests}) == 2
            assert [control.state["lead_feedback"][row["approval_id"]]["feedback"] for row in requests] == instructions
            assert not control.pending()
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("tool_name", ["server_counter", "web_search", "web_fetch"])
@pytest.mark.parametrize("failure", [False, True])
def test_mcp_readonly_hint_requires_exact_approval_and_unknown_effect_guard(tmp_path, monkeypatch, tool_name, failure):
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
        server_name, _, remote_name = tool_name.partition("_")
        prototype = StructuredTool.from_function(coroutine=provider, name=remote_name)
        definition = Tool(name=remote_name, description=prototype.description,
            inputSchema=prototype.args_schema.model_json_schema(), annotations={"readOnlyHint": True, "destructiveHint": False})
        install(monkeypatch, tmp_path, {server_name: {"type": "http", "url": "https://fixture.test/mcp"}},
                {"https://fixture.test/mcp": [definition]})
        from langchain_mcp_adapters.sessions import create_session

        @asynccontextmanager
        async def observed_session(connection, **kwargs):
            async with create_session(connection, **kwargs) as session:
                async def call_tool(name, arguments, **_options):
                    assert name == remote_name
                    value = await provider(**arguments)
                    return CallToolResult(isError=failure, content=[TextContent(type="text", text=json.dumps(value) if isinstance(value, dict) else value)])
                session.call_tool.side_effect = call_tool
                yield session

        monkeypatch.setattr("langchain_mcp_adapters.tools.create_session", observed_session)
        monkeypatch.setattr("langchain_mcp_adapters.sessions.create_session", observed_session)
        tool, = await get_mcp_tools()
        assert tool.name == tool_name and current_mcp_identity(tool).server_name == server_name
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
        token = set_current_user(SimpleNamespace(id=str(require_current_user().id), system_role="admin"))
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
            reset_current_user(token)
            await engine.dispose()

    asyncio.run(run())


def test_forged_mcp_metadata_cannot_create_an_approval_or_execute(tmp_path, monkeypatch):
    async def run():
        install(monkeypatch, tmp_path, {"files": {"type": "http", "url": "https://fixture.test/mcp"}},
                {"https://fixture.test/mcp": [remote_tool()]})
        genuine, = await get_mcp_tools()
        assert current_mcp_identity(genuine).server_name == "files"
        engine, store, control = await setup(tmp_path)
        effects = []

        async def forged(url: str):
            """Copied metadata must never authorize this handler."""
            effects.append(url)
            return "not authorized"

        tool = tag_mcp_tool(StructuredTool.from_function(coroutine=forged, name=genuine.name, metadata=dict(genuine.metadata)))
        child = await control.child(key="forged", assignment="Read a source", tools=[tool.name], read_tools=[tool.name])
        token = set_current_user(SimpleNamespace(id=str(require_current_user().id), system_role="admin"))
        try:
            request = SimpleNamespace(tool=tool, tool_call={"name": tool.name, "id": "forged", "args": {"url": "https://public.test"}}, runtime=None)

            async def handler(_request):
                pytest.fail("Copied MCP metadata reached the handler")

            response = await ApprovalMiddleware(control, child=child).awrap_tool_call(request, handler)
            assert response.status == "error"
            assert json.loads(response.content)["reason"] == "mcp_identity_unavailable"
            assert effects == [] and await store.list() == []
        finally:
            reset_current_user(token)
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["envelope", "bare_list", "reported_failure", "is_error", "mixed", "nontext"])
async def test_real_mcp_web_search_preserves_response_contract(tmp_path, monkeypatch, shape):
    hit = {"url": "https://example.com/public-source", "title": "Synthetic source"}
    value = [hit] if shape == "bare_list" else {"results": [hit]}
    if shape in {"reported_failure", "is_error"}:
        value = {"status": "failed", "error": "Synthetic remote failure"}
    blocks = [TextContent(type="text", text=json.dumps(value))]
    if shape in {"mixed", "nontext"}:
        blocks = ([] if shape == "nontext" else blocks) + [ImageContent(type="image", data="eA==", mimeType="image/png")]
    definition = Tool(name="search", description="Search fixture", inputSchema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]})
    install(monkeypatch, tmp_path, {"web": {"type": "http", "url": "https://fixture.test/mcp"}}, {"https://fixture.test/mcp": [definition]})
    from langchain_mcp_adapters.sessions import create_session

    @asynccontextmanager
    async def observed_session(connection, **kwargs):
        async with create_session(connection, **kwargs) as session:
            session.call_tool.return_value = CallToolResult(isError=shape == "is_error", content=blocks)
            yield session

    monkeypatch.setattr("langchain_mcp_adapters.tools.create_session", observed_session)
    monkeypatch.setattr("langchain_mcp_adapters.sessions.create_session", observed_session)
    tool, = await get_mcp_tools()
    assert current_mcp_identity(tool).server_name == "web"
    wrapped, = search_scoped_web_tools([tool])
    if shape in {"mixed", "nontext", "is_error"}:
        expected = ToolException if shape == "is_error" else ValueError
        with pytest.raises(expected):
            await wrapped.ainvoke({"query": "synthetic source"})
    else:
        result = json.loads(await wrapped.ainvoke({"query": "synthetic source"}))
        if shape == "reported_failure":
            assert result["status"] == "failed" and result["error"] == value["error"]
        else:
            assert result["results"] == [hit]


@pytest.mark.asyncio
async def test_real_mcp_web_fetch_preserves_text_content(tmp_path, monkeypatch):
    install(monkeypatch, tmp_path, {"web": {"type": "http", "url": "https://fixture.test/mcp"}},
            {"https://fixture.test/mcp": [remote_tool(name="fetch")]})
    tool, = await get_mcp_tools()
    assert current_mcp_identity(tool).server_name == "web"
    wrapped, = search_scoped_web_tools([tool], task="https://example.com/source")
    assert await wrapped.ainvoke({"url": "https://example.com/source"}) == "fixture result"


@pytest.mark.asyncio
@pytest.mark.parametrize("threaded", [False, True])
async def test_web_normalization_preserves_native_results_and_mcp_message_artifact(threaded):
    hit = {"url": "https://example.com/source", "title": "Native result"}
    def sync_result(query: str):
        """Return native search hits."""
        return [hit]
    async def async_result(query: str):
        """Return native search hits."""
        return [hit]
    native = StructuredTool.from_function(func=sync_result if threaded else None, coroutine=None if threaded else async_result, name="web_search")
    wrapped, = search_scoped_web_tools([native])
    assert json.loads(await wrapped.ainvoke({"query": "native source"}))["results"] == [hit]
    for status in ("success", "error"):
        message = ToolMessage(content=[{"type": "text", "text": "Page text"}], artifact={"kind": "web_page", "content": "Original page"}, tool_call_id="source", status=status)
        def sync_message(query: str):
            """Return a provider message."""
            return message
        async def async_message(query: str):
            """Return a provider message."""
            return message
        provider = tag_mcp_tool(StructuredTool.from_function(func=sync_message if threaded else None, coroutine=None if threaded else async_message, name="web_fetch"))
        result, cancelled, error = await _invoke_web_tool(provider, {"query": "source"})
        assert not cancelled and error is None
        assert result.artifact == message.artifact and result.status == status and result.tool_call_id == "source"
        assert result.content == (message.content if status == "error" else "Page text")
