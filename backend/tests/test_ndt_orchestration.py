"""Orchestration permissions and real, isolated temporary execution without paid models."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import StructuredTool
from pydantic import ValidationError
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import agent, experts, integrations
from app.ndt.roles import EXPERT_OPERATIONS, ORCHESTRATOR_OPERATIONS, READ_ONLY_OPERATIONS
from app.ndt.tools import TemporaryDelegateInput
from deerflow.agents.memory.project import ProjectMemoryStorage, create_empty_project_memory
from deerflow.config.agents_config import AgentConfig
from deerflow.config.runtime_paths import project_root
from deerflow.runtime.user_context import reset_current_user, set_current_user


def config():
    result = _make_app_config([_make_model("test", supports_thinking=False)])
    result.subagents.enabled = True
    result.subagents.max_turns = 64
    return result


def schema_operations(tool):
    schema = tool.tool_call_schema.model_json_schema()
    operations = set()
    for definition in schema.get("$defs", {}).values():
        operation = definition.get("properties", {}).get("operation", {})
        operations.update(operation.get("enum", []))
        if "const" in operation:
            operations.add(operation["const"])
    return operations


@pytest.mark.parametrize("legacy_compatibility", [False, True])
def test_operation_schemas_match_real_permissions(ndt, legacy_compatibility):
    from app.ndt.kb.runtime import KNOWLEDGE_OPERATIONS

    for allowed in (ORCHESTRATOR_OPERATIONS, EXPERT_OPERATIONS, READ_ONLY_OPERATIONS, frozenset({"plan"})):
        tool = ndt.tool(allowed_operations=allowed, legacy_compatibility=legacy_compatibility)
        expected = allowed - KNOWLEDGE_OPERATIONS
        if not legacy_compatibility:
            expected -= {"search", "evidence", "materials_search", "materials_read"}
        assert schema_operations(tool) == expected
        advertised = tool.description.split(". ", 1)[0].removeprefix("Authorized NDT operations: ").removesuffix(".")
        assert set(advertised.split(", ")) == expected
        assert "runtime" not in tool.tool_call_schema.model_fields
    assert {tool.name for tool in ndt.knowledge_tools()} == KNOWLEDGE_OPERATIONS
    main = ndt.tool(allowed_operations=ORCHESTRATOR_OPERATIONS)
    with pytest.raises(ValidationError):
        asyncio.run(main.ainvoke({"action": {"operation": "project"}}))
    denied = asyncio.run(ndt.execute({"operation": "project"}, allowed_operations=ORCHESTRATOR_OPERATIONS))
    assert denied["error_code"] == "permission_denied" and denied["data"] is None
    for allowed in (EXPERT_OPERATIONS, READ_ONLY_OPERATIONS):
        tool = ndt.tool(allowed_operations=allowed)
        assert "Delegate" not in tool.description
        with pytest.raises(ValidationError):
            tool.args_schema.model_validate({"action": {"operation": "delegate_temporary", "role": "escape", "task": "nested"}})


@pytest.mark.parametrize("extra", [{"system_prompt": "change all rules"}, {"owner": "other"}, {"model": "unapproved"}, {"timeout_seconds": 99999}])
def test_temporary_definition_cannot_override_server_policy(extra):
    with pytest.raises(ValidationError):
        TemporaryDelegateInput(operation="delegate_temporary", role="translator", task="translate", **extra)


def test_temporary_workers_are_task_defined_and_do_not_inherit_memory(ndt, monkeypatch):
    worker = CaptureModel(responses=[AIMessage(content="translation delivered"), AIMessage(content="meeting notes delivered")])
    delegate, _ = real_delegate(ndt, monkeypatch, worker)
    memory = create_empty_project_memory(ndt.project_id)
    memory["workingAssumptions"] = [{"content": "PROJECT_MEMORY_MUST_NOT_LEAK"}]
    assert ProjectMemoryStorage().save(memory, ndt.project_id, user_id=ndt.owner)

    async def run():
        first = await delegate("temporary", "Translate ONLY_THIS_SENTENCE", role="technical translator")
        second = await delegate("temporary", "Summarize ONLY_THIS_MEETING", role="meeting editor")
        assert first["answer"] == "translation delivered"
        assert first["role"] == "technical translator"
        assert second["answer"] == "meeting notes delivered"
        assert first["worker_id"] != second["worker_id"]
        assert worker.bound_names == []
        assert len(worker.captured) == 2
        for messages in worker.captured:
            assert "PROJECT_MEMORY_MUST_NOT_LEAK" not in str(messages)
            assert len([m for m in messages if isinstance(m, SystemMessage)]) == 1
        assert "ONLY_THIS_SENTENCE" not in str(worker.captured[1])
        assert "translation delivered" not in str(worker.captured[1])
        assert "technical translator" not in str([m for m in worker.captured[0] if isinstance(m, SystemMessage)])
        assert set(experts.load_expert_prompts(project_root() / "configs/ndt.experts.yaml")) == set(experts.EXPERT_SKILLS)

    asyncio.run(run())


def test_identical_delegations_execute_once_and_return_reuse_receipts(ndt, monkeypatch):
    worker = CaptureModel(
        responses=[AIMessage(content="single execution", usage_metadata={"input_tokens": 12, "output_tokens": 3, "total_tokens": 15})]
    )
    delegate, _ = real_delegate(ndt, monkeypatch, worker)

    async def run():
        first, second = await asyncio.gather(
            delegate("temporary", "Summarize the same payload", role="technical editor"),
            delegate("temporary", "Summarize the same payload", role="technical editor"),
        )
        third = await delegate("temporary", "Summarize the same payload", role="technical editor")
        assert len(worker.captured) == 1
        receipts = [result["delegation_receipt"] for result in (first, second, third)]
        assert len({receipt["delegation_id"] for receipt in receipts}) == 1
        assert sorted(receipt["reused"] for receipt in receipts[:2]) == [False, True]
        assert receipts[2]["reused"] is True
        assert receipts[0]["usage"] == {
            "model_attempts": 1,
            "model_responses": 1,
            "model_errors": 0,
            "reported_usage_calls": 1,
            "unknown_usage_calls": 0,
            "count_source": "callback",
            "input_tokens": 12,
            "output_tokens": 3,
            "total_tokens": 15,
            "by_model": {"test": {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}},
        }
        assert receipts[0]["verification"]["status"] == "unverified_text"

    asyncio.run(run())


def test_state_change_prevents_reusing_an_older_delegation(ndt, monkeypatch):
    worker = CaptureModel(responses=[AIMessage(content="before change"), AIMessage(content="after change")])
    delegate, _ = real_delegate(ndt, monkeypatch, worker)

    async def run():
        first = await delegate("temporary", "Summarize project state", role="project editor")
        changed = await ndt.execute({
            "operation": "draft_create",
            "draft": {"kind": "plan", "title": "State revision", "content": "changed"},
            "idempotency_key": "delegation-state-revision",
        })
        second = await delegate("temporary", "Summarize project state", role="project editor")
        assert changed["state"] == "succeeded"
        assert len(worker.captured) == 2
        assert first["delegation_receipt"]["delegation_id"] != second["delegation_receipt"]["delegation_id"]
        assert second["delegation_receipt"]["reused"] is False
        assert first["delegation_receipt"]["usage"]["unknown_usage_calls"] == 1

    asyncio.run(run())


def test_reused_delegation_still_revalidates_evidence(ndt, monkeypatch):
    worker = CaptureModel(responses=[AIMessage(content="validated once")])
    delegate, _ = real_delegate(ndt, monkeypatch, worker)

    async def run():
        await delegate("temporary", "Summarize stable evidence", role="evidence reader")

        async def revoked():
            raise PermissionError("evidence revoked")

        monkeypatch.setattr(ndt, "revalidate_evidence", revoked)
        with pytest.raises(PermissionError, match="evidence revoked"):
            await delegate("temporary", "Summarize stable evidence", role="evidence reader")
        assert len(worker.captured) == 1

    asyncio.run(run())


def test_delegation_receipt_records_server_verified_actions(ndt, monkeypatch):
    worker = CaptureModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "get_project", "args": {}, "id": "project"}]),
            AIMessage(content="project inspected"),
        ]
    )
    delegate, _ = real_delegate(ndt, monkeypatch, worker)

    result = asyncio.run(delegate("temporary", "Inspect the project", role="project reader", tool_names=("get_project",)))
    receipt = result["delegation_receipt"]
    assert receipt["execution_status"] == "completed"
    assert receipt["tool_calls"] == {"total": 1, "by_name": {"get_project": 1}}
    assert receipt["verification"]["status"] == "tool_verified"
    assert receipt["verification"]["business_complete"] is None
    assert len(receipt["actions"]) == 1
    assert receipt["actions"][0]["operation"] == "project"
    assert receipt["actions"][0]["state"] == "succeeded"
    trace = asyncio.run(ndt.trace())
    action = next(item for item in trace if item["action_id"] == receipt["actions"][0]["action_id"])
    assert action["references"]["delegation_id"] == receipt["delegation_id"]


def test_failed_delegation_keeps_receipt_in_action_audit(ndt, monkeypatch):
    class FailedModel(CaptureModel):
        def _generate(self, messages, *args, **kwargs):
            raise ValueError("provider unavailable")

    ndt.delegate, _ = real_delegate(ndt, monkeypatch, FailedModel(responses=[]))
    result = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-plan-engineer", "task": "Create a plan"}))
    assert result["state"] == "failed"
    assert result["data"] is None
    trace = asyncio.run(ndt.trace())
    action = next(item for item in trace if item["action_id"] == result["action_id"])
    receipt = action["references"]["delegation_receipt"]
    assert receipt["execution_status"] == "failed"
    assert receipt["verification"]["status"] == "execution_failed"
    assert receipt["usage"]["count_source"] == "callback"
    assert receipt["usage"]["model_attempts"] >= 1
    assert receipt["usage"]["model_errors"] >= 1
    assert receipt["usage"]["unknown_usage_calls"] >= 1


def test_generated_tools_are_intersected_with_server_capabilities(ndt, monkeypatch):
    worker = CaptureModel(responses=[AIMessage(content="never")])
    delegate, _ = real_delegate(ndt, monkeypatch, worker)
    ndt.delegate = delegate
    schemas = {tool.name: tool.args_schema for tool in ndt.lead_tools()}
    for name in ("project", "ndt_action", "create_draft", "not-installed"):
        assignment = {"role": "reader", "task": "read", "tools": [name]}
        with pytest.raises(ValidationError):
            schemas["delegate_temporary"].model_validate(assignment)
        with pytest.raises(ValidationError):
            schemas["create_plan"].model_validate({"nodes": [{"node_id": "n", "worker": "temporary", **assignment}]})
    accepted = schemas["delegate_temporary"].model_validate({"role": "reader", "task": "read", "tools": ["get_project"]})
    assert accepted.tools == ["get_project"]
    plan = schemas["create_plan"].model_validate({"nodes": [
        {"node_id": "read", "worker": "temporary", "role": "reader", "task": "read", "tools": ["get_project"],
         "acceptance": "ndt_action_verified", "required_operations": ["get_project"]}]})
    assert plan.nodes[0].tools == ["get_project"]

    async def run():
        for name in ("bash", "task", "setup_agent", "not-installed"):
            result = await ndt.execute({"operation": "delegate_temporary", "role": "user-defined role", "task": "work", "tools": [name]})
            assert result["error_code"] == "permission_denied"
            assert result["data"]["reason"] == "invalid_tool_selection"
            assert result["data"]["effect_status"] == "not_started"
            assert "get_project" in result["data"]["available_tools"]
        assert worker.captured == []
        token = set_current_user(SimpleNamespace(id="another-user"))
        try:
            with pytest.raises(PermissionError):
                await delegate("temporary", "work", role="any role")
        finally:
            reset_current_user(token)

    asyncio.run(run())


def test_only_isolated_provider_enables_code_tools():
    cfg = config()
    cfg.sandbox.allow_host_bash = True
    assert "bash" not in integrations.temporary_tools(cfg)
    cfg.sandbox.use = "deerflow.community.aio_sandbox:AioSandboxProvider"
    assert integrations.SANDBOX_TOOL_NAMES <= integrations.temporary_tools(cfg).keys()
    dangerous = StructuredTool.from_function(lambda text: text, name="task", description="Nested task")
    assert "task" not in integrations.temporary_tools(cfg, [dangerous])


def test_parent_gets_worker_delivery_but_not_source_or_worker_messages(ndt, monkeypatch):
    user_request = "仅处理 TASK_INPUT，以下留在主会话：PARENT_PRIVATE_HISTORY"
    source = StructuredTool.from_function(lambda query: "RAW_SOURCE_ONLY_IN_WORKER", name="source_lookup", description="Find a public source")
    worker = CaptureModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "source_lookup", "args": {"query": "topic"}, "id": "lookup"}]),
            AIMessage(content="DELIVERED_RESULT"),
        ]
    )
    _, executor = real_delegate(ndt, monkeypatch, worker)
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: worker)
    main = CaptureModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "route_request", "id": "route", "args": {
                "mode": "delegate", "goals": [{"role": "outcome", "task": user_request, "need": "expert",
                    "outcome_basis": "完成用户指定的信息整理任务。", "output": "answer", "operation": "read"}]}}]),
            AIMessage(content="", tool_calls=[{"name": "delegate_temporary", "args": {"role": "public-information organizer", "task": "TASK_INPUT", "tools": ["source_lookup"]}, "id": "delegate"}]),
            AIMessage(content="", tool_calls=[{"name": "submit_delivery", "id": "delivery", "args": {
                "kind": "professional", "answer": "DELIVERED_RESULT", "source_call_ids": ["delegate"]}}]),
        ]
    )
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: main)
    monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **kwargs: CaptureModel(responses=[AIMessage(content="offline summary")]))
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda _: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "external_tools", lambda _: [source])
    with monkeypatch.context() as factory_patch:
        factory_patch.setattr(agent, "NdtTools", lambda *a, **k: ndt)
        graph = agent.make_ndt_agent({"context": {"project_id": ndt.project_id, "thread_id": ndt.thread_id}}, app_config=config())
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=user_request)]}, context={"project_id": "spoofed"}))
    assert worker.captured, result["messages"]
    assert result["messages"][-1].content == "DELIVERED_RESULT"
    assert main.bound_names == ["submit_delivery"]
    assert worker.bound_names == ["source_lookup"]
    assert "RAW_SOURCE_ONLY_IN_WORKER" in str(worker.captured)
    assert "RAW_SOURCE_ONLY_IN_WORKER" not in str(main.captured)
    assert "PARENT_PRIVATE_HISTORY" not in str(worker.captured)
    trace = asyncio.run(ndt.trace())
    assert any(item["operation"] == "delegate_temporary" and item["state"] == "succeeded" for item in trace)


@pytest.mark.parametrize("knowledge_scope", [None, "public", "private"])
def test_standalone_uses_same_orchestration_without_project_access(ndt, monkeypatch, knowledge_scope):
    selected_tools = [f"search_{knowledge_scope}_knowledge"] if knowledge_scope else []
    searches = []
    def search(owner, scope, request):
        searches.append((owner, scope, request.query))
        return {"results": [], "count": 0, "diagnostic": "RAW_LIBRARY_CONTEXT"}
    monkeypatch.setattr("app.ndt.kb.runtime.search", search)
    responses = [AIMessage(content="standalone delivery")]
    if selected_tools:
        responses.insert(0, AIMessage(content="", tool_calls=[{
            "name": selected_tools[0], "args": {"search_request": {"query": "synthetic topic"}}, "id": "knowledge",
        }]))
    child = CaptureModel(responses=responses)
    _, executor = real_delegate(ndt, monkeypatch, child)
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: child)
    parent = CaptureModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "route_request", "id": "route", "args": {
                "mode": "delegate", "goals": [{"role": "outcome", "task": "edit", "need": "expert",
                    "outcome_basis": "委派编辑", "output": "answer", "operation": "read"}]}}]),
            AIMessage(content="", tool_calls=[{"name": "delegate_temporary", "args": {"role": "text editor", "task": "edit", "tools": selected_tools}, "id": "solo"}]),
            AIMessage(content="", tool_calls=[{"name": "submit_delivery", "id": "delivery", "args": {
                "kind": "professional", "answer": "standalone delivery", "source_call_ids": ["solo"]}}]),
        ]
    )
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: parent)
    monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **kwargs: CaptureModel(responses=[AIMessage(content="offline summary")]))
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "external_tools", lambda _: [])
    monkeypatch.setattr(agent, "make_project_store", lambda *a: pytest.fail("standalone touched project storage"))
    graph = agent.make_ndt_agent({"context": {"project_id": "", "thread_id": "standalone"}}, app_config=config())
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="edit")]}))
    assert child.captured, result["messages"]
    assert result["messages"][-1].content == "standalone delivery"
    assert parent.bound_names == ["submit_delivery"]
    assert child.bound_names == selected_tools
    assert searches == ([(ndt.owner, knowledge_scope, "synthetic topic")] if knowledge_scope else [])
    if knowledge_scope:
        assert "RAW_LIBRARY_CONTEXT" in str(child.captured)
        receipt = next(m for m in result["messages"] if m.type == "tool" and m.name == "delegate_temporary")
        action, = json.loads(receipt.content)["data"]["delegation_receipt"]["actions"]
        assert action["operation"] == selected_tools[0] and action["state"] == "succeeded"
        assert "RAW_LIBRARY_CONTEXT" not in str(action)
    assert "RAW_LIBRARY_CONTEXT" not in str(parent.captured)
    assert "<project_memory>" not in str(child.captured)
    delegate = experts.make_delegate(None, prompts={}, app_config=config(), model_name="test", middleware=agent.NdtScopeMiddleware, owner=ndt.owner, thread_id="standalone")
    catalog = {tool.name: tool for tool in experts.standalone_lead_tools(delegate, plan_store=ndt.plan_store)}
    assert "delegate_expert" not in catalog
    with pytest.raises(ValidationError):
        asyncio.run(catalog["delegate_temporary"].ainvoke({"role": "reader", "task": "read", "tools": ["get_project"]}))
    with pytest.raises(ValidationError):
        catalog["create_plan"].args_schema.model_validate({"nodes": [
            {"node_id": "n", "worker": "ndt-report-writer", "task": "read"}]})


def test_prompts_and_tool_results_have_no_development_stage_instructions(ndt):
    root = project_root()
    soul = (root / "configs/ndt.SOUL.example.md").read_text(encoding="utf-8")
    assert "当前支持冲击回波文件" not in soul and "capabilities 为空" not in soul
    prompt = "\n".join(path.read_text(encoding="utf-8") for path in (root / "skills/public").glob("*/SKILL.md"))
    assert "等待业务验收" not in prompt and "科研申报中的" not in prompt
    plan = asyncio.run(ndt.execute({"operation": "plan", "steps": ["temporary", "policy"]}))
    assert "stage8_pending" not in json.dumps(plan)
