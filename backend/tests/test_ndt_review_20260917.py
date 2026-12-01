"""Regression coverage for the September 17 NDT review."""

import asyncio
import importlib
import json
import sys
import threading
import pytest
from contextlib import suppress
from types import SimpleNamespace

from langchain.agents import create_agent
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import Field
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import agent, experts
from app.ndt.schemas import NdtDeliverableCreateRequest, NdtDeliverablePatchRequest
from app.ndt.services import NdtConflictError
from deerflow.config.runtime_paths import project_root
from deerflow.config.agents_config import AgentConfig
from deerflow.config.tool_config import ToolConfig


class CaptureModel(FakeMessagesListChatModel):
    captured: list = Field(default_factory=list)
    bound_names: list = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        self.bound_names[:] = [tool.name for tool in tools]
        return self

    def _generate(self, messages, *args, **kwargs):
        self.captured.append(list(messages))
        return super()._generate(messages, *args, **kwargs)


def real_delegate(ndt, monkeypatch, model, *, integrations=(), web_search_enabled=None, approval_runtime=None, research_run=None):
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    executor = importlib.import_module("deerflow.subagents.executor")
    for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
        monkeypatch.setattr(experts, name, getattr(executor, name))
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: model)
    cfg = approval_runtime.app_config if approval_runtime else _make_app_config([_make_model("test", supports_thinking=False)])
    cfg.subagents.max_turns = 64
    if integrations:
        cfg.tools = [ToolConfig(name=tool.name, group="web", use=f"deerflow.community.simple_web.tools:{tool.name}_tool") for tool in integrations]
    prompts = experts.load_expert_prompts(project_root() / "configs/ndt.experts.yaml")
    delegate = experts.make_delegate(ndt, prompts=prompts, app_config=cfg, model_name="test", middleware=agent.NdtScopeMiddleware, integrations=integrations, web_search_enabled=bool(integrations) if web_search_enabled is None else web_search_enabled, approval_runtime=approval_runtime, research_run=research_run)
    return delegate, executor


@pytest.mark.parametrize("scope", ["public", "private"])
def test_standards_web_tools_require_orchestrator_authorization(ndt, monkeypatch, scope):
    from app.ndt.roles import ORCHESTRATOR_OPERATIONS
    from app.ndt import tools as ndt_tools

    assert "allow_web" in json.dumps(ndt.tool(allowed_operations=ORCHESTRATOR_OPERATIONS).args_schema.model_json_schema())
    model = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"name": f"search_{scope}_standards", "args": {"search": {"query": "引水隧洞"}}, "id": "local-search"}]),
        AIMessage(content="local results"),
        AIMessage(content="official directory"),
    ])
    searches = []
    def standard_search(owner, selected_scope, request):
        searches.append((owner, selected_scope, request.query))
        return {"results": [], "count": 0, "generation": None, "legacy_generation": None}
    monkeypatch.setattr(ndt_tools, "standard_search", standard_search)
    search = StructuredTool.from_function(lambda query: query, name="web_search", description="Search public pages")
    fetch = StructuredTool.from_function(lambda url: url, name="web_fetch", description="Read public pages")
    delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=[search, fetch])
    ndt.delegate = delegate
    local = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-standards-expert", "task": "Check local evidence"}))
    assert local["state"] == "succeeded"
    assert local["data"]["standard_search_calls"] == 1
    assert local["data"]["standard_evidence_count"] == 0
    assert local["data"]["evidence_status"] == "no_local_evidence"
    assert searches == [(ndt.owner, scope, "引水隧洞")]
    knowledge_names = {
        "search_public_knowledge", "search_private_knowledge", "read_public_evidence", "read_private_evidence",
        "search_public_standards", "search_private_standards", "read_public_standard", "read_private_standard",
    }
    assert set(model.bound_names) == {"ndt_action", "web_search", "web_fetch", "research_progress"} | knowledge_names
    trace = asyncio.run(ndt.trace())
    assert any(row["operation"] == f"search_{scope}_standards" and row["state"] == "succeeded" for row in trace)
    premature = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-standards-expert", "task": "Find official directory", "allow_web": True}))
    assert premature["state"] == "failed" and premature["error_code"] == "permission_denied"
    online = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-standards-expert", "task": "Check local evidence", "allow_web": True, "local_check_action_id": local["action_id"]}))
    assert online["state"] == "succeeded"
    assert set(model.bound_names) == {"ndt_action", "web_search", "web_fetch", "research_progress"} | knowledge_names
    online_plan = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-plan-engineer", "task": "Plan", "allow_web": True}))
    assert online_plan["state"] == "succeeded"
    assert set(model.bound_names) == {"ndt_action", "web_search", "web_fetch", "research_progress"} | knowledge_names


def test_standards_web_authorization_does_not_count_generic_knowledge_search(ndt, monkeypatch):
    from app.ndt import tools as ndt_tools
    from app.ndt.models import NdtActionRow

    monkeypatch.setattr(ndt_tools, "search_library", lambda *args: {"results": [], "count": 0, "generation": None})
    model = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "search_public_knowledge", "args": {"search": {"query": "template"}}, "id": "generic-search"}]),
        AIMessage(content="No standards search performed"),
    ])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model)
    local = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-standards-expert", "task": "Check local standards"}))
    assert local["state"] == "succeeded"
    assert local["data"]["evidence_status"] == "local_search_not_run"
    assert local["data"]["standard_search_calls"] == 0

    async def retain_pre_split_receipt():
        async with ndt.sf() as session:
            row = await session.get(NdtActionRow, local["action_id"])
            row.references = {**row.references, "standard_search_calls": 1}
            row.references.pop("standard_search_audit_version", None)
            await session.commit()

    asyncio.run(retain_pre_split_receipt())
    blocked = asyncio.run(ndt.execute({
        "operation": "delegate", "expert": "ndt-standards-expert", "task": "Search public web",
        "allow_web": True, "local_check_action_id": local["action_id"],
    }))
    assert blocked["state"] == "failed" and blocked["error_code"] == "permission_denied"


def test_quality_reviewer_can_page_through_long_draft(ndt, monkeypatch):
    from test_ndt_result_references import seed_results

    marker = "CRITICAL_MIDDLE_FINDING_20260917"
    content = "A" * 18000 + marker + "Z" * 18000
    _, published, _ = asyncio.run(seed_results(ndt))
    draft = asyncio.run(ndt.datasets.projects.create_deliverable(ndt.project_id, NdtDeliverableCreateRequest(
        kind="report", title="Long report", content=content, published_result_ids=[published]), idempotency_key="long"))
    model = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "draft_read", "deliverable_id": draft.deliverable_id}}, "id": "read"}]),
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "draft_read", "deliverable_id": draft.deliverable_id, "offset": 16000, "expected_version": draft.version}}, "id": "middle"}]),
        AIMessage(content="review completed"),
    ])
    delegate, _ = real_delegate(ndt, monkeypatch, model)
    asyncio.run(delegate("ndt-quality-reviewer", "Review the saved report"))
    tools = [message for batch in model.captured for message in batch if isinstance(message, ToolMessage)]
    assert tools
    assert any(marker in message.content for message in tools), [message.content[:1000] for message in tools]
    assert all("read_file" not in message.content for message in tools)
    assert all(len(json.loads(message.content)["data"]["content"]) <= 8000 for message in tools)
    assert "read_file" not in model.bound_names


def test_cancelled_delegate_joins_child_and_prevents_late_draft(ndt, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = type(ndt).dispatch

    async def delayed(scoped, action, refs, **kwargs):
        if action.operation == "draft_create":
            entered.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
        return await original(scoped, action, refs, **kwargs)

    monkeypatch.setattr(type(ndt), "dispatch", delayed)
    model = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "draft_create", "draft": {"kind": "report", "title": "Written after stop", "content": "late content"}, "idempotency_key": "late-save"}}, "id": "save"}], usage_metadata={"input_tokens": 30, "output_tokens": 10, "total_tokens": 40}),
        AIMessage(content="saved"),
    ])
    delegate, executor = real_delegate(ndt, monkeypatch, model)
    finished = []
    cleanup = executor.cleanup_background_task

    def capture_cleanup(task_id):
        finished.append(executor.get_background_task_result(task_id))
        cleanup(task_id)

    monkeypatch.setattr(experts, "cleanup_background_task", capture_cleanup)
    usage = []
    recorder = SimpleNamespace(record_external_llm_usage_records=usage.extend)
    runtime = SimpleNamespace(config={"callbacks": [recorder]}, tool_call_id="cancel-save")

    async def run():
        task = asyncio.create_task(delegate("ndt-report-writer", "Save a report", runtime=runtime, write_operations=["draft_create"]))
        try:
            async with asyncio.timeout(8):
                while not entered.is_set():
                    await asyncio.sleep(0.01)
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            assert finished and finished[0].execution_finished.is_set()
            assert finished[0].status == executor.SubagentStatus.CANCELLED
            assert sum(row["total_tokens"] for row in usage) == 40
            assert not await ndt.datasets.projects.list_deliverables(ndt.project_id)
        finally:
            release.set()
        drafts = await ndt.datasets.projects.list_deliverables(ndt.project_id)
        assert not drafts
        trace = await ndt.trace()
        assert any(row["operation"] == "draft_create" and row["state"] == "interrupted" for row in trace)

    asyncio.run(run())


def test_draft_pages_preserve_complete_content_and_reject_changed_version(ndt):
    async def run():
        content = "中文分页🙂\n" * 5000
        row = await ndt.datasets.projects.create_deliverable(ndt.project_id, NdtDeliverableCreateRequest(kind="report", title="Paged", content=content), idempotency_key="paged")
        offset, pages = 0, []
        while offset is not None:
            result = await ndt.execute({"operation": "draft_read", "deliverable_id": row.deliverable_id, "offset": offset, "expected_version": row.version})
            assert result["state"] == "succeeded"
            pages.append(result["data"]["content"])
            offset = result["data"]["next_offset"]
        assert "".join(pages) == content
        await ndt.datasets.projects.update_deliverable(row.deliverable_id, NdtDeliverablePatchRequest(expected_version=row.version, content="changed"), idempotency_key="changed")
        stale = await ndt.execute({"operation": "draft_read", "deliverable_id": row.deliverable_id, "offset": 8000, "expected_version": row.version})
        assert stale["error_code"] == "stale_version" and stale["data"] is None
        unpinned = await ndt.execute({"operation": "draft_read", "deliverable_id": row.deliverable_id, "offset": 8000})
        assert unpinned["error_code"] == "stale_version"

    asyncio.run(run())


def test_material_pages_check_content_hash_and_scope(ndt, tmp_path, monkeypatch):
    from test_knowledge_scope_isolation import _configure_roots
    from deerflow.knowledge import storage

    public = _configure_roots(tmp_path, monkeypatch)
    private = storage._knowledge_root_path(user_id=ndt.owner)
    private.mkdir(parents=True)
    content = "中文普通资料🙂\n" * 2400
    path = private / "material.md"
    path.write_text(content, encoding="utf-8")
    public.joinpath("material.md").write_text("Public", encoding="utf-8")

    async def run():
        offset, pages, expected_hash = 0, [], None
        while offset is not None:
            result = await ndt.execute({"operation": "materials_read", "file_path": "material.md", "scope": "private", "offset": offset, "expected_hash": expected_hash})
            assert result["state"] == "succeeded"
            data = result["data"]
            assert "resolved_path" not in data
            pages.append(data["content"])
            offset, expected_hash = data["next_offset"], data["content_hash"]
        assert "".join(pages) == content
        path.write_text("Changed", encoding="utf-8")
        stale = await ndt.execute({"operation": "materials_read", "file_path": "material.md", "scope": "private", "offset": 8000, "expected_hash": expected_hash})
        assert stale["error_code"] == "stale_version"
        separate = await ndt.execute({"operation": "materials_read", "file_path": "material.md", "scope": "public"})
        assert separate["error_code"] == "permission_denied"
        from deerflow.runtime.user_context import reset_current_user, set_current_user
        token = set_current_user(SimpleNamespace(id=ndt.owner, system_role="admin"))
        try:
            separate = await ndt.execute({"operation": "materials_read", "file_path": "material.md", "scope": "public"})
            assert separate["data"]["content"] == "Public"
        finally:
            reset_current_user(token)

    asyncio.run(run())


def test_safety_terminated_expert_does_not_succeed(ndt, monkeypatch):
    model = CaptureModel(responses=[AIMessage(content="stopped", additional_kwargs={"safety_termination": {"reason": "blocked"}})])
    delegate, _ = real_delegate(ndt, monkeypatch, model)
    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-standards-expert", "task": "Review"}))
    assert result["state"] == "failed" and result["error_code"] == "tool_failed"


def test_probe_child_usage_callback(ndt, monkeypatch):
    child = CaptureModel(responses=[AIMessage(content="expert result", usage_metadata={"input_tokens": 100, "output_tokens": 50, "total_tokens": 150})])
    delegate, _ = real_delegate(ndt, monkeypatch, child)
    ndt.delegate = delegate
    main = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "delegate", "expert": "ndt-standards-expert", "task": "Read standards"}}, "id": "delegate"}], usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}),
        AIMessage(content="main answer", usage_metadata={"input_tokens": 20, "output_tokens": 5, "total_tokens": 25}),
    ])

    class Recorder(BaseCallbackHandler):
        def __init__(self):
            self.records = []
            self.external = []

        def on_llm_end(self, response, **kwargs):
            for generation in response.generations:
                for item in generation:
                    self.records.append(item.message.usage_metadata)

        def record_external_llm_usage_records(self, records):
            self.external.extend(records)

    recorder = Recorder()
    graph = create_agent(main, tools=[ndt.tool()])
    asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="delegate")]}, config={"callbacks": [recorder]}))
    observed = sum((record or {}).get("total_tokens", 0) for record in recorder.records)
    print(f"USAGE PROBE: parent callbacks={observed}, external={recorder.external}, child_actual=150")
    assert child.captured
    assert observed == 40
    assert sum(record["total_tokens"] for record in recorder.external) == 150
    assert len(recorder.external) == 1


def test_repro_lost_save_retry_new_key_conflicts(ndt):
    async def run():
        service = ndt.datasets.projects
        draft = await service.create_deliverable(ndt.project_id, NdtDeliverableCreateRequest(kind="report", title="Report", content="v1"), idempotency_key="create")
        update = NdtDeliverablePatchRequest(expected_version=draft.version, content="v2")
        saved = await service.update_deliverable(draft.deliverable_id, update, idempotency_key="first-save")
        replay = await service.update_deliverable(draft.deliverable_id, update, idempotency_key="first-save")
        assert replay.version == saved.version
        try:
            await service.update_deliverable(draft.deliverable_id, update, idempotency_key="new-key-on-retry")
        except NdtConflictError:
            print("REPRO: same-key retry succeeds; frontend-style new-key retry conflicts")
        else:
            raise AssertionError("Expected stale version")

    asyncio.run(run())


def test_expert_provider_error_is_reported_as_failure(ndt, monkeypatch):
    class FailedModel(CaptureModel):
        def _generate(self, messages, *args, **kwargs):
            raise ValueError("invalid api key")

    delegate, _ = real_delegate(ndt, monkeypatch, FailedModel(responses=[]))
    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-standards-expert", "task": "Review standards"}))
    assert result["state"] == "failed"
    assert result["error_code"] == "tool_failed"
    assert result["data"] is None


def test_ndt_main_repairs_unpaired_tool_history(ndt, monkeypatch):
    monkeypatch.setattr(agent, "_create_summarization_middleware", lambda **kwargs: None)
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda owner: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "NdtTools", lambda *a, **k: ndt)
    main = CaptureModel(responses=[AIMessage(content="continued")])
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: main)
    cfg = _make_app_config([_make_model("test", supports_thinking=False)])
    cfg.subagents.enabled = False
    cfg.memory.enabled = False
    cfg.memory.injection_enabled = False
    graph = agent.make_ndt_agent({"context": {"project_id": ndt.project_id, "thread_id": ndt.thread_id}}, app_config=cfg)

    async def run():
        await ndt.bind()
        history = [
            HumanMessage(content="review"),
            AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "project"}}, "id": "interrupted-tool"}]),
            HumanMessage(content="continue after stop"),
        ]
        await graph.ainvoke({"messages": history})
        sent = main.captured[-1]
        call_ids = {call["id"] for message in sent if isinstance(message, AIMessage) for call in message.tool_calls}
        result_ids = {message.tool_call_id for message in sent if isinstance(message, ToolMessage)}
        assert not call_ids - result_ids

    asyncio.run(run())
