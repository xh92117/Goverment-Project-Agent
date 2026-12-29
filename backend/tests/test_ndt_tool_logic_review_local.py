"""Local-only review reproductions; assertions describe the observed defects."""
import asyncio
from types import SimpleNamespace
import pytest

from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from test_ndt_phase_approvals import setup
from test_ndt_review_20260917 import CaptureModel
from app.ndt.approvals import ApprovalMiddleware, checkpoint_resume_input
from app.ndt.integrations import search_scoped_web_tools
from app.ndt.research import ResearchRun


@pytest.mark.parametrize("content, expected", [("Error: partial write", "failed"), ('{"status":"failed"}', "failed"),
    ('{"status":"ok","results":[]}', "empty"), ("", "empty"), ("OK", "succeeded"),
    ([{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}], "succeeded"),
    ([{"type": "text", "text": "Error: request failed"}, {"type": "image", "data": "AAAA"}], "failed")])
def test_shared_result_classifier_preserves_real_failure_and_media_results(content, expected):
    from langchain_core.messages import ToolMessage
    from deerflow.tools.results import tool_result_outcome
    assert tool_result_outcome(ToolMessage(content=content, tool_call_id="result")) == expected


def test_user_cancel_takes_precedence_over_execution_timeout(monkeypatch):
    import importlib, sys
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    module = importlib.import_module("deerflow.subagents.executor")
    result = module.SubagentResult(task_id="cancel-race", trace_id="test", status=module.SubagentStatus.RUNNING)
    result.request_cancel(reason="timeout")
    result.request_cancel()
    result.request_cancel(reason="timeout")
    assert result.cancel_reason == "user" and result.cancel_event.is_set()


@pytest.mark.parametrize("choice", ["once", "phase"])
def test_parallel_once_does_not_renew_the_same_phase_twice(tmp_path, choice):
    async def run():
        engine, store, control = await setup(tmp_path)
        control.app_config.subagents.approvals.max_tool_calls_per_phase = 1
        effects = []
        async def search(query: str):
            """Read a public source."""
            effects.append(query)
            await asyncio.sleep(0.01)
            return {"results": [query]}
        tool = StructuredTool.from_function(coroutine=search, name="web_search")
        child = await control.child(key="parallel", assignment="Read three sources", tools=[tool.name])
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[
            {"name": tool.name, "args": {"query": str(i)}, "id": f"call-{i}"}
            for i in range(3)]), AIMessage(content="done")])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
            config = {"configurable": child.checkpoint_config()}
            first = await graph.ainvoke({"messages": [HumanMessage(content="Read")]}, config)
            assert first.get("__interrupt__")
            pending = control.pending()
            print("INITIAL", effects, "pending", len(pending), "stage", child.info["stage"])
            row = pending[0]
            await store.decide(row["approval_id"], revision=row["revision"], option_id=choice, idempotency_key="allow-only-one-more-call")
            await control.refresh()
            before = len(effects)
            resumed = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            print("RESUMED", effects, "delta", len(effects)-before, "stage", child.info["stage"], "pending", len(control.pending()))
            assert len(effects)-before <= 1
            assert child.info["stage"] == 2
        await engine.dispose()
    asyncio.run(run())


def test_file_version_is_checked_at_actual_write_boundary(tmp_path):
    import json
    from deerflow.config.paths import get_paths
    from deerflow.sandbox.file_versions import approved_file_versions
    from deerflow.sandbox.tools import file_approval_binding, write_file_tool, str_replace_tool
    async def run():
        engine, store, control = await setup(tmp_path)
        paths = get_paths()
        directory = paths.sandbox_outputs_dir(store.thread_id, user_id=store.owner)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "boundary.txt"
        runtime = SimpleNamespace(state={"thread_data": {
            "workspace_path": str(paths.sandbox_work_dir(store.thread_id, user_id=store.owner)),
            "uploads_path": str(paths.sandbox_uploads_dir(store.thread_id, user_id=store.owner)),
            "outputs_path": str(directory)}}, context={"thread_id": store.thread_id}, config={})
        virtual = "/mnt/user-data/outputs/boundary.txt"
        path.write_text("approved", encoding="utf-8")
        bound = await file_approval_binding(runtime, virtual)
        guard = bound["file_guard"]
        token = approved_file_versions.set({(guard["sandbox_id"], guard["path"]): bound["resource_version"]})
        try:
            path.write_text("external-change", encoding="utf-8")
            result = await write_file_tool.coroutine(runtime, "write", virtual, "replacement")
            assert json.loads(result)["effect_status"] == "not_started"
            assert path.read_text(encoding="utf-8") == "external-change"
        finally:
            approved_file_versions.reset(token)
        bound = await file_approval_binding(runtime, virtual)
        token = approved_file_versions.set({(guard["sandbox_id"], guard["path"]): bound["resource_version"]})
        try:
            assert await str_replace_tool.coroutine(runtime, "edit", virtual, "external-change", "new-version") == "OK"
            assert path.read_text(encoding="utf-8") == "new-version"
            # The same authorization cannot overwrite its own changed version.
            assert json.loads(await write_file_tool.coroutine(runtime, "write", virtual, "again"))["effect_status"] == "not_started"
        finally:
            approved_file_versions.reset(token)
        await engine.dispose()
    asyncio.run(run())


def test_stage_report_cannot_claim_missing_required_write(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="report-real", assignment="Save report", tools=["read_file", "write_file"])
        child.info.update(require_stage_report=True, acceptance={"required_tools": ["write_file"]}, successful_tools=["read_file"])
        middleware = ApprovalMiddleware(control, child=child)
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{
            "name": "stage_progress", "args": {"outcome": "complete", "summary": "done", "remaining": []}, "id": "report"}])])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "reports.db")) as saver:
            graph = create_agent(model=model, tools=middleware.tools, middleware=[middleware], checkpointer=saver)
            result = await graph.ainvoke({"messages": [HumanMessage(content="Save report")]}, {"configurable": child.checkpoint_config()})
            assert result.get("__interrupt__")
            assert child.info["stage_report"]["outcome"] == "partial"
            assert child.info["stage_report"]["remaining"] == ["工具未成功：write_file"]
        await engine.dispose()
    asyncio.run(run())


def test_complete_stage_report_delivers_without_extra_model_call(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="ready-real", assignment="Read source", tools=["read_file"])
        child.info.update(require_stage_report=True, acceptance={"required_tools": ["read_file"]}, successful_tools=["read_file"])
        middleware = ApprovalMiddleware(control, child=child)
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{
            "name": "stage_progress", "args": {"outcome": "complete", "summary": "Source read and result provided", "remaining": []}, "id": "report"}])])
        graph = create_agent(model=model, tools=middleware.tools, middleware=[middleware])
        result = await graph.ainvoke({"messages": [HumanMessage(content="Read")]})
        assert result["messages"][-1].content == "Source read and result provided"
        assert child.info["model_calls"] == 1
        assert not control.pending()
        await engine.dispose()
    asyncio.run(run())


def test_loop_limit_pauses_and_restarts_from_durable_marker(tmp_path):
    from app.ndt.approvals import ApprovalRuntime
    from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware
    async def run():
        engine, store, control = await setup(tmp_path)
        effects = []
        async def search(query: str):
            """Search a source."""
            effects.append(query)
            return {"results": [query]}
        tool = StructuredTool.from_function(coroutine=search, name="web_search")
        child = await control.child(key="loop", assignment="Read", tools=[tool.name])
        loop = LoopDetectionMiddleware(warn_threshold=1, hard_limit=2)
        loop.execution_controller = child
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{
            "name": tool.name, "args": {"query": "repeat"}, "id": str(i)}]) for i in range(2)] + [AIMessage(content="done")])
        config = {"configurable": child.checkpoint_config()}
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "loop.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child), loop], checkpointer=saver)
            result = await graph.ainvoke({"messages": [HumanMessage(content="Read")]}, config)
            assert result.get("__interrupt__") and len(effects) == 1
        row = control.pending()[0]
        assert row["proposal"]["reason_code"] == "no_result"
        await store.decide(row["approval_id"], revision=1, option_id="phase", idempotency_key="loop-phase")
        saved = await store.snapshot()
        # Simulate a crash between request commit and marker persistence.
        saved["runtime"]["children"][child.phase_id].pop("loop_approval_id", None)
        restored = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
        await restored.refresh()
        child = await restored.child(key="loop", assignment="Read", tools=[tool.name])
        fresh_loop = LoopDetectionMiddleware(warn_threshold=1, hard_limit=2)
        fresh_loop.execution_controller = child
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "loop.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(restored, child=child), fresh_loop], checkpointer=saver)
            result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            assert not result.get("__interrupt__") and len(effects) == 2
            assert child.info["stage"] == 2 and "loop_approval_id" not in child.info
            assert child.info["tool_calls"] == 2 and child.info["stage_tool_calls"] == 1
            assert 0 < child.info["stage_tool_limit"] <= restored.app_config.subagents.approvals.max_tool_calls_per_phase
            assert child.info["allowed_tools"] == [tool.name]
        await engine.dispose()
    asyncio.run(run())


def test_explicit_refresh_charges_budget_and_keeps_previous_body(tmp_path):
    import json
    async def run():
        engine, store, control = await setup(tmp_path)
        calls = []
        async def fetch(url: str):
            """Read current data."""
            calls.append(url)
            return {"status": "ok", "content": "Public current record version " + str(len(calls))}
        research = ResearchRun(control.app_config.subagents.research)
        batch = research.begin(research_id=None, binding=("owner",), goals=["current value"], assignment="Read", limits={"web_fetch": 3})
        url = "https://example.org/current"
        wrapped = search_scoped_web_tools([StructuredTool.from_function(coroutine=fetch, name="web_fetch")], task=url, research=batch)[0]
        first = json.loads(await wrapped.ainvoke({"url": url}))
        cached = json.loads(await wrapped.ainvoke({"url": url}))
        refreshed = json.loads(await wrapped.ainvoke({"url": url, "refresh": True}))
        assert cached["content"] == first["content"] and refreshed["content"] != first["content"]
        assert len(calls) == 2 and len(batch.task.evidence) == 2
        assert batch.remaining["web_fetch"] == 1
        import time
        for source in batch.task.evidence.values():
            source["fetched_at"] = time.time() - research.config.fetch_cache_ttl_seconds - 1
        expired = json.loads(await wrapped.ainvoke({"url": url}))
        assert expired["content"] != refreshed["content"]
        assert len(calls) == 3 and batch.remaining["web_fetch"] == 0
        await engine.dispose()
    asyncio.run(run())


def test_executor_timeout_waits_for_cleanup_then_requests_phase_approval(tmp_path, monkeypatch):
    import importlib, sys
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    module = importlib.import_module("deerflow.subagents.executor")
    SubagentExecutor, SubagentStatus = module.SubagentExecutor, module.SubagentStatus
    get_background_task_result, cleanup_background_task = module.get_background_task_result, module.cleanup_background_task
    from deerflow.subagents.config import SubagentConfig
    async def run():
        engine, store, control = await setup(tmp_path)
        calls, cleanups = [], []
        async def search(query: str):
            """Read a slow source."""
            calls.append(query)
            try:
                await asyncio.sleep(5)
            finally:
                cleanups.append(query)
        tool = StructuredTool.from_function(coroutine=search, name="web_search")
        child = await control.child(key="timeout", assignment="Read slow source", tools=[tool.name])
        def checkpoint_context():
            return AsyncSqliteSaver.from_conn_string(str(tmp_path / "timeout-graph.db"))
        child.checkpoint_context = checkpoint_context
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{
            "name": tool.name, "args": {"query": "slow"}, "id": "slow-call"}])])
        executor = SubagentExecutor(SubagentConfig(name="timeout-worker", description="read", timeout_seconds=1, tools=[tool.name], skills=[]),
                                    [tool], app_config=control.app_config, parent_model="test", execution_controller=child)
        async def build(task):
            return {"messages": [HumanMessage(content=task)]}, [tool], None
        executor._build_initial_state = build
        executor._create_agent = lambda tools, deferred_setup=None, checkpointer=None: create_agent(
            model=model, tools=tools, middleware=[ApprovalMiddleware(control, child=child)], checkpointer=checkpointer)
        task_id = executor.execute_async("Read", task_id=child.phase_id)
        async with asyncio.timeout(10):
            while not get_background_task_result(task_id).execution_finished.is_set():
                await asyncio.sleep(0.02)
        result = get_background_task_result(task_id)
        assert result.status == SubagentStatus.WAITING_APPROVAL
        assert calls == cleanups == ["slow"]
        row = control.pending()[0]
        assert row["proposal"]["reason_code"] == "phase_time"
        assert child.info["resume_mode"] == "continue"
        assert (await store.snapshot())["state"] == "waiting_approval"
        async with checkpoint_context() as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
            assert (await graph.aget_state({"configurable": child.checkpoint_config()})).next
        cleanup_background_task(task_id)
        # Rebuild both controller and executor as after a process restart.
        from app.ndt.approvals import ApprovalRuntime
        await store.decide(row["approval_id"], revision=1, option_id="phase", idempotency_key="timeout-resume")
        saved = await store.snapshot()
        restored = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
        await restored.refresh()
        resumed_child = await restored.child(key="timeout", assignment="Read slow source", tools=[tool.name])
        resumed_child.checkpoint_context = checkpoint_context
        choice, approved = await restored.resolve(await store.get(row["approval_id"]), return_row=True)
        await restored.apply_stage(approved, choice, resumed_child)
        async def fast_search(query: str):
            """Read a recovered source."""
            calls.append(query)
            return {"results": [query]}
        fast_tool = StructuredTool.from_function(coroutine=fast_search, name="web_search")
        next_model = CaptureModel(responses=[AIMessage(content="Recovered read completed")])
        resumed_executor = SubagentExecutor(SubagentConfig(name="timeout-worker", description="read", timeout_seconds=5, tools=[tool.name], skills=[]),
                                    [fast_tool], app_config=control.app_config, parent_model="test", execution_controller=resumed_child)
        resumed_executor._build_initial_state = build
        resumed_executor._create_agent = lambda tools, deferred_setup=None, checkpointer=None: create_agent(
            model=next_model, tools=[fast_tool], middleware=[ApprovalMiddleware(restored, child=resumed_child)], checkpointer=checkpointer)
        resumed_id = resumed_executor.execute_async("Read", task_id=resumed_child.phase_id)
        async with asyncio.timeout(10):
            while not get_background_task_result(resumed_id).execution_finished.is_set():
                await asyncio.sleep(0.02)
        resumed = get_background_task_result(resumed_id)
        assert resumed.status == SubagentStatus.COMPLETED and len(calls) == 2
        assert resumed_child.phase_id == child.phase_id and resumed_child.info["stage"] == 2
        assert resumed_child.info["tool_calls"] == 2 and resumed_child.info["successful_calls"] == 1
        assert not restored.pending()
        cleanup_background_task(resumed_id)
        await engine.dispose()
    asyncio.run(run())


def test_generic_write_binding_detects_external_file_changes(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="file", assignment="Write file", tools=["write_file"])
        from deerflow.config.paths import get_paths
        path = get_paths().sandbox_outputs_dir(store.thread_id, user_id=store.owner) / "review-existing.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("version-one", encoding="utf-8")
        call = {"name": "write_file", "args": {"path": "/mnt/user-data/outputs/review-existing.txt", "content": "replace"}}
        before = await child.binding(call)
        path.write_text("updated-by-user", encoding="utf-8")
        after = await child.binding(call)
        print("FILE_VERSION_DETECTED", before != after)
        assert before != after
        await engine.dispose()
    asyncio.run(run())


def test_duplicate_stage_resolution_is_idempotent(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="stage", assignment="Read", tools=["web_search"])
        middleware = ApprovalMiddleware(control, child=child)
        row = await middleware._stage_proposal("phase_budget")
        await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="single-stage-decision")
        await control.refresh()
        async def same_proposal(reason):
            return (await store.list())[0]
        middleware._stage_proposal = same_proposal
        await asyncio.gather(middleware._stage_request("phase_budget"), middleware._stage_request("phase_budget"))
        print("SINGLE_DECISION_STAGE", child.info["stage"])
        assert child.info["stage"] == 2
        await engine.dispose()
    asyncio.run(run())


def test_truncated_page_can_be_refetched_with_larger_limit(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        calls = []
        url = "https://example.org/document"
        async def fetch(url: str, max_chars: int = 80):
            """Read a document with a configurable body limit."""
            calls.append(max_chars)
            return {"status": "ok", "content": ("Valid public document body. " * 100)[:max_chars], "truncated": True}
        original = StructuredTool.from_function(coroutine=fetch, name="web_fetch")
        research = ResearchRun(control.app_config.subagents.research)
        batch = research.begin(research_id=None, binding=("owner",), goals=["Read full document"], assignment="Read", limits={"web_fetch": 3})
        wrapped = search_scoped_web_tools([original], task=url, research=batch)[0]
        import json
        first = json.loads(await wrapped.ainvoke({"url": url, "max_chars": 80}))
        second = json.loads(await wrapped.ainvoke({"url": url, "max_chars": 1000}))
        print("FETCH_LIMITS", calls, "LENGTHS", len(first["content"]), len(second["content"]))
        assert len(second["content"]) > len(first["content"])
        await engine.dispose()
    asyncio.run(run())


def test_successful_read_is_not_a_completed_delivery(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="report", assignment="Generate and save a report", tools=["read_file", "write_file"])
        child.info["require_stage_report"] = True
        child.info["acceptance"] = {"required_tools": ["write_file"]}
        child.info["stage_tool_calls"] = 1
        child.info["successful_calls"] = 1
        middleware = ApprovalMiddleware(control, child=child)
        result = await middleware.aafter_agent({"messages": [AIMessage(content="I read the source but could not generate or save the requested report.")]}, SimpleNamespace())
        print("UNFINISHED_NON_WEB_GATE", result)
        assert result is not None
        await engine.dispose()
    asyncio.run(run())


def test_textual_write_error_is_not_recorded_as_success(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        async def write(content: str):
            """Simulate a writer reporting an I/O error as plain text."""
            return "Error: I/O failure after a partial write"
        tool = StructuredTool.from_function(coroutine=write, name="write_file")
        child = await control.child(key="write-error", assignment="Save file", tools=[tool.name])
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": tool.name, "args": {"content": "value"}, "id": "write"}]), AIMessage(content="done")])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
            config = {"configurable": child.checkpoint_config()}
            paused = await graph.ainvoke({"messages": [HumanMessage(content="Save")]}, config)
            assert paused.get("__interrupt__")
            row = control.pending()[0]
            await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="allow-one-write-then-check")
            await control.refresh()
            result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            print("TEXT_ERROR", "successful_calls", child.info["successful_calls"], "paused", bool(result.get("__interrupt__")))
            assert child.info["successful_calls"] == 0
            assert result.get("__interrupt__")
        await engine.dispose()
    asyncio.run(run())
