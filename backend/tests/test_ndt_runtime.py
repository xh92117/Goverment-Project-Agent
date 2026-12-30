"""NDT expert execution uses the real scheduler and scoped tools, with a fake LLM."""

import asyncio
import importlib
import sys
from types import SimpleNamespace

from app.ndt import worker_runner
import pytest
import yaml
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import agent
from app.ndt.analysis_requirements import analysis_input_requirements, asks_for_analysis_inputs
from app.ndt.experts import make_delegate
from app.ndt.research import ResearchMiddleware
from deerflow.agents import runtime as shared_runtime
from deerflow.agents.middlewares.summarization_middleware import AgentBaseSummarizationMiddleware
from deerflow.config.runtime_paths import project_root
from deerflow.runtime.user_context import reset_current_user, set_current_user


class ExpertModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        assert {tool.name for tool in tools} == {
            "get_project", "list_actions", "list_deliverables", "read_draft", "list_datasets", "get_dataset",
            "get_capabilities", "list_published_results", "list_software", "get_software_sop", "preflight_software",
            "search_public_knowledge", "search_private_knowledge",
            "read_public_evidence", "read_private_evidence",
            "search_public_standards", "search_private_standards",
            "read_public_standard", "read_private_standard",
        }
        return self


@pytest.mark.parametrize(("task", "checklist"), [
    ("请先指出继续分析所需的最少资料；不要启动分析。\n用户补充：记录尚未收到。", True),
    ("列出开始计算所需的必要输入。", True),
    ("我计划在项目计算厚度。目前缺少原件。请列出开始计算所需的必要输入；不要启动分析。", True),
    ("请先查本项目的数据版本。请列出开始计算所需的必要输入。", False),
    ("列出开始计算所需的必要输入；核查已登记的数据版本。", False),
    ("读取已选软件的说明并报告所需输入。", False),
])
def test_analysis_checklist_scope_does_not_replace_other_requested_work(task, checklist):
    assert asks_for_analysis_inputs(task) is checklist


def test_reflection_depth_input_requirements_separate_calibration_and_comparison():
    task = "请列出继续核算的最低资料。\n用户补充：我想计算冲击回波记录中反射界面的深度。"
    requirements = analysis_input_requirements(task)
    assert requirements is not None
    assert any("波速" in item for item in requirements.required)
    assert all("厚度" not in item for item in requirements.required)
    assert [condition for condition, _ in requirements.conditional] == ["缺少适用波速且选择已知厚度法校准时", "需要与设计值比对时"]
    assert analysis_input_requirements("请列出核算冲击回波反射层深度所需的资料。") == requirements
    assert analysis_input_requirements(task.replace("冲击回波", "脉冲超声")) is None
    assert analysis_input_requirements(task.replace("最低资料。", "最低资料；同时读取项目数据。")) is None


def test_real_expert_scheduler_scope_and_trace(ndt, monkeypatch):

    # conftest pre-mocks the executor for legacy imports; this check needs real execution.
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor")
    executor = importlib.import_module("deerflow.subagents.executor")
    for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
        monkeypatch.setattr(worker_runner, name, getattr(executor, name))

    model = ExpertModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "get_project", "args": {}, "id": "facts"}]),
            AIMessage(content="", tool_calls=[{"name": "delegate_expert", "args": {"expert": "ndt-report-writer", "task": "forbidden"}, "id": "nested"}]),
            AIMessage(content="已读取项目；不能再次委派。缺少检测软件不妨碍方案草稿。"),
        ]
    )
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: model)
    app_config = _make_app_config([_make_model("test", supports_thinking=False)])
    app_config.subagents.max_turns = 64
    prompts = yaml.safe_load((project_root() / "configs/ndt.experts.yaml").read_text(encoding="utf-8"))
    delegate = make_delegate(ndt, prompts=prompts, app_config=app_config, model_name="test", middleware=agent.NdtScopeMiddleware)

    async def run():
        await ndt.bind()
        result = await delegate("ndt-plan-engineer", "编写方案框架")
        assert result["expert"] == "ndt-plan-engineer"
        assert "方案草稿" in result["answer"]
        trace = await ndt.trace()
        assert any(row["operation"] == "project" and row["state"] == "succeeded" for row in trace)
        # Nested delegation is rejected by the child's tool schema before dispatch.
        assert not any(row["operation"] == "delegate" for row in trace)
        token = set_current_user(SimpleNamespace(id="owner-b"))
        try:
            with pytest.raises(PermissionError):
                await delegate("ndt-plan-engineer", "越权访问")
        finally:
            reset_current_user(token)

    asyncio.run(run())


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("mode", ["qa", "plan", "analysis", "report"])
def test_modes_and_server_delegation_switch(ndt, monkeypatch, enabled, mode):
    from deerflow.config.agents_config import AgentConfig

    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda owner: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: "model")
    summary_model = FakeMessagesListChatModel(responses=[])
    monkeypatch.setattr(shared_runtime, "create_chat_model", lambda **kwargs: summary_model)
    monkeypatch.setattr(agent, "build_ndt_orchestrator", lambda **kwargs: kwargs)
    app_config = _make_app_config([_make_model("test", supports_thinking=False)])
    app_config.subagents.enabled = enabled
    graph = agent.make_ndt_agent({"context": {"project_id": "ndt-project", "thread_id": "thread-a", "ndt_mode": mode, "subagent_enabled": True}}, app_config=app_config)
    assert "按本轮用户请求和会话中可核验的材料选择处理路径" in graph["system_prompt"]
    assert "当前为项目对话" in graph["system_prompt"]
    assert 0 < len(graph["middleware"]) <= 10
    # Project intake follows the request, not the legacy display-mode selector.
    assert graph["mode"] == "general" and graph["operations"] is not None
    assert graph["project_intake"] is enabled and graph["delegation_enabled"] is enabled
    context = next(m for m in graph["middleware"] if isinstance(m, agent.NdtDynamicContextMiddleware))
    assert "ndt-plan-engineer" not in graph["system_prompt"]
    assert ("ndt-plan-engineer" in "\n".join(context.instructions)) is enabled
    expected = {"create_plan", "inspect_plan", "resume_plan", "ask_clarification", "read_knowledge_handoff"}
    if enabled:
        expected.update({"delegate_expert", "delegate_temporary"})
    assert {tool.name for tool in graph["tools"]} == expected
    summary = next(item for item in graph["middleware"] if isinstance(item, AgentBaseSummarizationMiddleware))
    assert not any(isinstance(item, ResearchMiddleware) for item in graph["middleware"])
    assert summary._summary_model.bound is summary_model
    assert summary._async_model_call.__self__ is graph["research_run"]
    assert callable(summary.input_budget_check)
    scope = next(item for item in graph["middleware"] if isinstance(item, agent.NdtScopeMiddleware))
    assert scope.may_summarize is summary.input_budget_check
