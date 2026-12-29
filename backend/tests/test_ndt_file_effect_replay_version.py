"""A historical file success must not stand in for changed current content."""

import hashlib
import json
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_ndt_approval_execution_guards import approve
from test_ndt_phase_approvals import setup
from test_ndt_review_20260917 import CaptureModel
from test_ndt_task_authorization import policy_for

from app.ndt import conversation_files as files
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, checkpoint_resume_input, digest
from deerflow.agents.thread_state import ThreadState
from deerflow.config.paths import Paths
from deerflow.runtime.user_context import require_current_user
from deerflow.sandbox import tools as sandbox_tools
from deerflow.sandbox.file_versions import FileVersionConflict
from deerflow.sandbox.local.local_sandbox import LocalSandbox


async def controller(tmp_path, monkeypatch):
    engine, store, old = await setup(tmp_path)
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)
    old.app_config.subagents.approvals.max_tool_calls_per_phase = 20

    async def principal(_policy):
        return require_current_user()

    control = ApprovalRuntime(store, config=old.config, app_config=old.app_config,
        task_policy=policy_for(store), principal_check=principal)
    control.lead_model = old.lead_model
    await control.initialize()
    control.research.resume_clock()
    return engine, store, control, paths


def request_for(store, child, tool, call_id, args, paths):
    runtime = SimpleNamespace(context={"user_id": store.owner, "thread_id": store.thread_id, "ndt_task_id": child.phase_id},
        config={}, state={"messages": [], "sandbox": {"sandbox_id": "local:replay"}, "thread_data": {
            "workspace_path": str(paths.sandbox_work_dir(store.thread_id, user_id=store.owner)),
            "uploads_path": str(paths.sandbox_uploads_dir(store.thread_id, user_id=store.owner)),
            "outputs_path": str(paths.sandbox_outputs_dir(store.thread_id, user_id=store.owner))}})
    return SimpleNamespace(tool=tool, runtime=runtime, tool_call={"name": tool.name, "id": call_id, "args": args})


async def invoke_native(control, child, request, effects):
    async def handler(current):
        effects.append(current.tool_call["id"])
        if current.tool.coroutine:
            value = await current.tool.coroutine(current.runtime, **current.tool_call["args"])
        else:
            value = current.tool.func(current.runtime, **current.tool_call["args"])
        return ToolMessage(content=value if isinstance(value, str) else json.dumps(value),
            tool_call_id=current.tool_call["id"], name=current.tool.name)
    return await ApprovalMiddleware(control, child=child).awrap_tool_call(request, handler)


@pytest.mark.asyncio
@pytest.mark.parametrize("same_worker", [True, False])
@pytest.mark.parametrize("external_change", [True, False])
async def test_conversation_repeat_revalidates_file_before_replay(tmp_path, monkeypatch, same_worker, external_change):
    engine, store, control, paths = await controller(tmp_path, monkeypatch)
    try:
        first = await control.child(key="producer", assignment="Create text", tools=["write_conversation_file"])
        args = {"filename": "answer.txt", "content": "Approved content"}
        effects = []
        result = await invoke_native(control, first, request_for(store, first, files.write_conversation_file, "first", args, paths), effects)
        payload = json.loads(result.content)
        proof = payload["conversation_output"]
        child = first
        if not same_worker:
            child = await control.child(key="reviser", assignment="Revise selected text", tools=["write_conversation_file"])
            child.info["input_output_versions"] = {proof["output_ref"]: proof["content_hash"]}
            args = {**args, "output_ref": proof["output_ref"]}
            await invoke_native(control, child, request_for(store, child, files.write_conversation_file, "first-revision", args, paths), effects)
        path = files._output_path(store.owner, store.thread_id, proof["creator_phase_id"], proof["filename"])
        if external_change:
            path.write_text("Outside receipt chain", encoding="utf-8")
        before = list(effects)
        request = request_for(store, child, files.write_conversation_file, "repeat", args, paths)
        if external_change:
            with pytest.raises(FileVersionConflict):
                await invoke_native(control, child, request, effects)
        else:
            replayed = await invoke_native(control, child, request, effects)
            assert replayed.status == "success" and json.loads(replayed.content)["status"] == "succeeded"
        assert effects == before
        assert path.read_text(encoding="utf-8") == ("Outside receipt chain" if external_change else "Approved content")
        assert await store.receipt(digest([store.run_id, child.phase_id, "repeat"])) is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("same_worker", [True, False])
async def test_sandbox_repeat_cannot_replay_success_for_externally_changed_file(tmp_path, monkeypatch, same_worker):
    engine, store, control, paths = await controller(tmp_path, monkeypatch)
    sandbox = LocalSandbox("local:replay")
    monkeypatch.setattr(sandbox_tools, "get_sandbox_provider", lambda: SimpleNamespace(get=lambda _id: sandbox))
    writes, actual_write = [], sandbox.write_file

    def observed_write(*args, **kwargs):
        writes.append(args[0])
        return actual_write(*args, **kwargs)

    monkeypatch.setattr(sandbox, "write_file", observed_write)
    try:
        first = await control.child(key="producer", assignment="Save selected file", tools=["write_file"])
        first.info["acceptance"] = {"required_tools": ["write_file"]}
        args = {"description": "Save selected file", "path": "/mnt/user-data/outputs/answer.txt", "content": "Approved content"}
        request = request_for(store, first, sandbox_tools.write_file_tool, "first", args, paths)
        await approve(control, store, first, request)
        effects = []
        result = await invoke_native(control, first, request, effects)
        assert result.content == "OK" and effects == ["first"]
        path = paths.sandbox_outputs_dir(store.thread_id, user_id=store.owner) / "answer.txt"
        assert path.read_text(encoding="utf-8") == "Approved content"
        path.write_text("Outside receipt chain", encoding="utf-8")
        child = first if same_worker else await control.child(key="other", assignment="Save same file", tools=["write_file"])
        request = request_for(store, child, sandbox_tools.write_file_tool, "repeat", args, paths)
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "repeat-graph.db")) as saver:
            graph = create_agent(model=CaptureModel(responses=[AIMessage(content="", tool_calls=[request.tool_call]), AIMessage(content="Done")]),
                tools=[sandbox_tools.write_file_tool], middleware=[ApprovalMiddleware(control, child=child)],
                state_schema=ThreadState, checkpointer=saver)
            config = {"configurable": child.checkpoint_config()}
            state = {**request.runtime.state, "messages": [HumanMessage(content="Save the selected file")]}
            result = await graph.ainvoke(state, config, context=request.runtime.context)
            assert path.read_text(encoding="utf-8") == "Outside receipt chain" and len(writes) == 1
            assert result.get("__interrupt__"), {
                "returned_messages": [m.content for m in result["messages"] if isinstance(m, ToolMessage)],
                "same_worker": same_worker,
                "acceptance_gaps": ApprovalMiddleware(control, child=child)._acceptance_gaps(),
            }
            rows = await store.list()
            assert len(rows) == 2
            pending, = [row for row in rows if row["state"] == "pending"]
            assert pending["phase_id"] == child.phase_id and pending["proposal"]["operation"] == "write_file"
            assert pending["proposal"]["binding"]["resource_version"] == hashlib.sha256(b"Outside receipt chain").hexdigest()
            assert pending["proposal"]["binding"]["file_guard"]["path"] == str(path.resolve())
            assert await store.receipt(digest([store.run_id, child.phase_id, "repeat"])) is None
            await store.decide(pending["approval_id"], revision=pending["revision"], option_id="stop", idempotency_key="decline-new-version")
            await control.refresh()
            stopped = await graph.ainvoke(await checkpoint_resume_input(graph, config), config, context=request.runtime.context)
            assert not stopped.get("__interrupt__") and len(writes) == 1
            assert path.read_text(encoding="utf-8") == "Outside receipt chain"
    finally:
        await engine.dispose()
