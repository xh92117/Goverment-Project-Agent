"""Worker admission, model configuration and per-turn model input invariants."""

import asyncio
import importlib
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_orchestrator_graph import route_request
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt
from test_ndt_web_wiring import public_tools

from app.ndt import agent, experts, worker_runner
from app.ndt.memory.middleware import MemoryContextMiddleware
from app.ndt.memory.service import MemoryService
from app.ndt.planning import _dependency_reader
from app.ndt.roles import EXPERT_SKILLS
from app.ndt.worker_context import WorkerExecutionContext, execution_of
from deerflow.agents.middlewares import dynamic_context_middleware
from deerflow.agents.middlewares.dynamic_context_middleware import is_dynamic_context_reminder
from deerflow.config.agents_config import AgentConfig
from deerflow.config.runtime_paths import project_root
from deerflow.subagents.config import SubagentConfig
from deerflow.tools.mcp_metadata import tag_mcp_tool


@pytest.mark.asyncio
@pytest.mark.parametrize("attachment,recall,mcp", [(True, True, True), (False, True, False), (True, False, False), (False, False, True)])
async def test_fixed_experts_keep_only_assigned_readers_with_web_skill(ndt, monkeypatch, attachment, recall, mcp):
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    module = importlib.import_module("deerflow.subagents.executor")
    cfg = _make_app_config([_make_model("test", supports_thinking=False)])
    cfg.memory.engineering.recall_enabled = recall
    memory = MemoryService(ndt.sf, owner=ndt.owner, project_id=ndt.project_id, thread_id=ndt.thread_id, config=cfg.memory)
    source = {"input_ref": "input", "content_hash": "a" * 64}
    goal = {"id": "g1", "need": "standard", "text": "核对材料", "operation": "read", "output": "answer"}
    control = SimpleNamespace(
        state_lock=threading.Lock(), state={"children": {}}, persist=None, pending=lambda: False,
        task_policy={}, task_contract_ref="contract", task_contract={"state": "ready", "goals": [goal], "inputs": [source]},
        selected_inputs=lambda goals, selected_refs: [source] if source["input_ref"] in selected_refs else [],
    )
    monkeypatch.setattr("app.ndt.conversation_files.conversation_input_binding", lambda **kwargs: None)

    async def inspect_bindings(job):
        # Stop before opening the approval phase. Exercise the real tool and skill filters.
        executor = module.SubagentExecutor(job.config, job.selected_tools)
        assert "web-research" in job.config.skills
        skills = [job.env.available_skills[name] for name in {EXPERT_SKILLS[job.expert], *job.config.skills}]
        tools = executor._apply_skill_allowed_tools(skills)
        assert job.env.configs[job.expert].system_injected_tools == ()
        return {"bound": {tool.name for tool in tools}, "injected": set(job.config.system_injected_tools)}

    monkeypatch.setattr(worker_runner.WorkerConfigurator, "open_phase", inspect_bindings)
    web = public_tools()
    if mcp:
        tag_mcp_tool(web[0])
    delegate = experts.make_delegate(
        ndt, prompts=experts.load_expert_prompts(project_root() / "configs/ndt.experts.yaml"),
        app_config=cfg, model_name="test", middleware=agent.NdtScopeMiddleware, integrations=web,
        approval_runtime=control, memory_context=MemoryContextMiddleware(memory), web_search_enabled=True,
    )
    contract = {"review_scope": {"user_goal_ids": ["g1"]}, "required_operations": [],
                "selected_input_refs": ["input"] if attachment else []}
    execution = WorkerExecutionContext(node_identity="check", node_contract=contract,
                                       dependency_reader=_dependency_reader({"source": ("hash", "上游正文")}, {}, None))
    readers = {"read_conversation_file", "memory_search", "memory_get", "read_dependency"}
    expected = {"read_dependency"}
    if attachment:
        expected.add("read_conversation_file")
    if recall:
        expected.update({"memory_search", "memory_get"})
    for expert in EXPERT_SKILLS:
        result = await delegate(expert, "核对材料", runtime=execution.bind(), allow_web=True)
        assert {"web_search", "web_fetch", "research_progress"} <= result["bound"], expert
        assert result["bound"] & readers == expected, expert
        assert result["injected"] == expected | ({"read_tool_output"} if mcp else set()), expert


def test_separate_project_task_lists_only_semantic_tool_names():
    contract = {"goals": [{"id": "g1", "work_order": "separate"}]}
    job = SimpleNamespace(
        expert="temporary", task="", inputs=[], input_goal_ids=["g1"], contract=contract, web_required=False,
        project_reads={"project", "draft_read", "search_private_knowledge"},
        execution=WorkerExecutionContext(node_contract={"required_operations": []}, approval_runtime=SimpleNamespace(task_contract=contract)),
        child=SimpleNamespace(info={"budget_goal_ids": ["g1"]}),
    )
    worker_runner.WorkerConfigurator._bind_phase_inputs(job)
    assert "get_project、read_draft、search_private_knowledge" in job.task


def test_explicit_attempt_context_never_mutates_parent_runtime():
    runtime = SimpleNamespace(context={"scope": "parent"}, tool_call_id="source")
    a = WorkerExecutionContext(node_identity="first")
    b = WorkerExecutionContext(node_identity="second")
    first, second = a.bind(runtime), b.bind(runtime)
    assert execution_of(first) is a and execution_of(second) is b
    assert runtime.context == {"scope": "parent"} and first.context is not second.context
    with pytest.raises(FrozenInstanceError):
        a.node_identity = "second"
    runtime.context["__ndt_execution"] = {"owner": "forged"}
    assert execution_of(runtime).owner == ""


@pytest.mark.asyncio
async def test_terminal_waiters_detach_on_timeout_cancel_and_finish(monkeypatch):
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    module = importlib.import_module("deerflow.subagents.executor")
    SubagentResult, SubagentStatus = module.SubagentResult, module.SubagentStatus

    result = SubagentResult(task_id="test", trace_id="trace", status=SubagentStatus.RUNNING)
    with pytest.raises(TimeoutError):
        await result.wait_until_terminal(0)
    waiting = asyncio.create_task(result.wait_until_terminal())
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert not result._terminal_callbacks and not result._finish_callbacks
    waiters = [asyncio.create_task(result.wait_until_terminal(5)) for _ in range(2)]
    await asyncio.sleep(0)
    assert await asyncio.to_thread(result.try_set_terminal, SubagentStatus.COMPLETED, result="ok")
    await asyncio.gather(*waiters)
    assert not result.execution_finished.is_set()
    await result.wait_until_terminal(0)
    await asyncio.to_thread(result.finish_execution)
    await result.wait_until_finished(0)
    assert not result._terminal_callbacks and not result._finish_callbacks


def worker_fixture(ndt, monkeypatch, *, thinking=True, effort=True, enabled=True):
    model = CaptureModel(responses=[AIMessage(content="已核实材料。")])
    _, module = real_delegate(ndt, monkeypatch, model)
    spec = _make_model("test", supports_thinking=thinking)
    spec.supports_reasoning_effort = effort
    cfg = _make_app_config([spec])
    cfg.subagents.max_concurrent_subagents = cfg.subagents.max_process_concurrent_subagents = 1
    prompts = experts.load_expert_prompts(project_root() / "configs/ndt.experts.yaml")
    delegate = experts.make_delegate(
        ndt, prompts=prompts, app_config=cfg, model_name="test", middleware=agent.NdtScopeMiddleware, thinking_enabled=enabled
    )
    return delegate, module, model


@pytest.mark.asyncio
async def test_waiting_approval_yields_both_slots_before_cleanup_and_reacquires(ndt, monkeypatch):
    delegate, module, _ = worker_fixture(ndt, monkeypatch)
    gate = module._ProcessSubagentCapacityGate()
    monkeypatch.setattr(module, "_process_capacity_gate", gate)
    paused, finish, entered = (threading.Event() for _ in range(3))
    starts = []

    async def execute(self, task, result):
        starts.append((task, gate.active))
        if len(starts) == 1:
            assert result.try_set_terminal(module.SubagentStatus.WAITING_APPROVAL)
            paused.set()
            assert await asyncio.to_thread(finish.wait, 15)
        else:
            entered.set()
            result.try_set_terminal(module.SubagentStatus.COMPLETED, result="done")
        return result

    async def run(task):
        return await delegate("temporary", task, role="reader", runtime=WorkerExecutionContext(node_identity=task).bind())

    with ThreadPoolExecutor(max_workers=2) as pool:
        monkeypatch.setattr(module, "_scheduler_pool", pool)
        monkeypatch.setattr(module.SubagentExecutor, "_aexecute", execute)
        first = asyncio.create_task(run("pending"))
        try:
            assert await asyncio.to_thread(paused.wait, 5)
            assert gate.active == 0
            other = asyncio.create_task(run("independent"))
            assert await asyncio.to_thread(entered.wait, 5)
            assert (await other)["execution_status"] == "completed"
            assert not first.done()
        finally:
            finish.set()
            response = await first
        assert response["execution_status"] == "waiting_approval"
        assert (await run("pending"))["execution_status"] == "completed"
        assert gate.active == 0 and [count for _, count in starts] == [1, 1, 1]


@pytest.mark.parametrize(
    "expert,thinking,effort,enabled,expected",
    [
        ("ndt-plan-engineer", True, True, True, (True, "low")),
        ("ndt-report-writer", True, True, True, (True, "low")),
        ("ndt-quality-reviewer", True, False, True, (True, None)),
        ("ndt-data-analyst", True, True, True, (True, "low")),
        ("ndt-plan-engineer", True, True, False, (False, None)),
        ("ndt-data-analyst", False, True, True, (False, None)),
        ("ndt-standards-expert", True, True, True, (False, None)),
        ("temporary", True, True, True, (False, None)),
    ],
)
def test_worker_reasoning_reaches_selected_model(ndt, monkeypatch, expert, thinking, effort, enabled, expected):
    delegate, module, model = worker_fixture(ndt, monkeypatch, thinking=thinking, effort=effort, enabled=enabled)
    calls = []

    def create(**kwargs):
        calls.append((kwargs["thinking_enabled"], kwargs.get("reasoning_effort")))
        return model

    monkeypatch.setattr(module, "create_chat_model", create)
    asyncio.run(delegate(expert, "核对本轮材料", role="reader" if expert == "temporary" else None))
    assert calls == [expected]
    defaults = SubagentConfig(name="other", description="other")
    assert not defaults.thinking_enabled and defaults.reasoning_effort is None


def lead_fixture(ndt, monkeypatch, model):
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda owner: ndt.datasets.projects._project_store)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "load_agent_soul", lambda *a, **k: None)
    monkeypatch.setattr(agent, "_create_summarization_middleware", lambda **kw: None)
    monkeypatch.setattr(agent, "create_chat_model", lambda **kw: model)
    monkeypatch.setattr(agent, "external_tools", lambda cfg: [])
    cfg = _make_app_config([_make_model("test", supports_thinking=False)])
    cfg.memory.enabled = False
    cfg.subagents.enabled = True
    return cfg


def test_standalone_direct_answer_with_delegation_disabled(ndt, monkeypatch):
    question, answer = "会议纪要是什么？", "会议纪要记录讨论和决定。"
    model = CaptureModel(responses=[route_request(question, answer=answer)])
    cfg = lead_fixture(ndt, monkeypatch, model)
    graph = agent.make_ndt_agent({"context": {"project_id": "", "thread_id": ndt.thread_id, "subagent_enabled": False}}, app_config=cfg)
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=question, id="user-id")]}))
    assert result["messages"][-1].text == answer and len(model.captured) == 1
    assert result["ndt_turn_id"] == "user-id"
    assert not any(is_dynamic_context_reminder(m) for m in result["messages"])
    assert "本轮委派已关闭" in next(m.text for m in model.captured[0] if is_dynamic_context_reminder(m))


def test_model_prefix_stable_across_dates_attachments_and_unavailable_experts(ndt, monkeypatch):
    question = "解释本次检测附件。"

    async def validated(datasets, project_id, attachments):
        assert project_id == ndt.project_id and len(attachments.inputs) == 1

    monkeypatch.setattr("app.ndt.orchestrator.state.validate_inputs", validated)
    route = route_request(question, need="unavailable")
    route.tool_calls[0]["args"]["goals"][0]["reason"] = "该测试未接入检测服务。"
    model = CaptureModel(responses=[route])
    cfg = lead_fixture(ndt, monkeypatch, model)
    prefixes = []
    for day in (11, 12, 13):
        clock = SimpleNamespace(now=lambda: datetime(2026, 1, day))
        monkeypatch.setattr(dynamic_context_middleware, "datetime", clock)
        if day == 12:
            monkeypatch.setattr(agent, "available_expert_skills", lambda cfg: {})
        attachment = {"dataset_id": f"dataset-{day}", "dataset_version": day, "raw_sha256": "a" * 64}
        graph = agent.make_ndt_agent(
            {
                "context": {
                    "project_id": ndt.project_id,
                    "thread_id": ndt.thread_id,
                    "subagent_enabled": day != 13,
                    "ndt_dataset_attachments": {"inputs": [attachment]},
                }
            },
            app_config=cfg,
        )
        result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=question, id="real-user")]}))
        assert not any(is_dynamic_context_reminder(m) for m in result["messages"])
        messages = model.captured[-1]
        prefix = next(m.text for m in messages if m.type == "system")
        prefixes.append(prefix.encode("utf-8"))
        assert "dataset-" not in prefix and "2026-01-" not in prefix and "当前不可派工" not in prefix
        human = [m for m in messages if isinstance(m, HumanMessage)]
        reminders = [m for m in human if is_dynamic_context_reminder(m)]
        assert len(reminders) == 1 and human[0] is reminders[0]
        assert human[1].id == "real-user" and human[1].text == question
        assert f"<current_date>2026-01-{day}" in reminders[0].text
        assert "已绑定 1 组项目检测附件" in reminders[0].text
        assert f"dataset-{day}" not in reminders[0].text and attachment["raw_sha256"] not in reminders[0].text
        assert ("当前不可派工" in reminders[0].text) is (day == 12)
        assert ("本轮委派已关闭" in reminders[0].text) is (day == 13)
    assert len(set(prefixes)) == 1


@pytest.mark.asyncio
async def test_project_worker_prompt_keeps_per_assignment_grants_out_of_system_message(ndt, monkeypatch):
    delegate, _, model = worker_fixture(ndt, monkeypatch)
    foreign = WorkerExecutionContext(owner=ndt.owner, thread_id=ndt.thread_id, project_id="outside-this-project")
    with pytest.raises(PermissionError, match="scope mismatch"):
        await delegate("ndt-plan-engineer", "读取方案", runtime=foreign.bind())
    assert not model.captured

    await delegate("ndt-plan-engineer", "读取方案")
    await delegate("ndt-plan-engineer", "更正方案", write_operations=("draft_update",))
    assert len(model.captured) == 2
    systems = [next(m.text for m in messages if m.type == "system").encode() for messages in model.captured]
    assert systems[0] == systems[1]
    reminders = [next(m.text for m in messages if is_dynamic_context_reminder(m)) for messages in model.captured]
    assert "update_draft" not in reminders[0] and "update_draft" in reminders[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("operations", [[], ["project"]])
async def test_preview_node_only_exposes_business_tools_when_accepted(ndt, monkeypatch, operations):
    from app.ndt.tools import PlanDocumentAcceptance

    delegate, _, model = worker_fixture(ndt, monkeypatch)
    contract = {"required_operations": operations, "required_tools": [], "output_refs": [],
                "review_scope": {"task": "起草方案供预览", "node_id": "draft", "user_goal_ids": ["g1"]}}
    runtime = WorkerExecutionContext(node_identity="draft:1", node_contract=contract).bind()
    await delegate("ndt-plan-engineer", "起草方案供预览", runtime=runtime,
                   document_acceptance=PlanDocumentAcceptance(kind="plan", intent="preview"))
    reminder = next(m.text for m in model.captured[-1] if is_dynamic_context_reminder(m))
    assert ("get_project" in reminder) is bool(operations)
    assert "create_draft" not in reminder
