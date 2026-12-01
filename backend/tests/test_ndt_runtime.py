"""NDT expert execution uses the real scheduler and scoped tools, with a fake LLM."""

import asyncio
import importlib
import sys
from types import SimpleNamespace

import pytest
import yaml
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import agent
from app.ndt.experts import make_delegate
from app.ndt.research import ResearchMiddleware
from deerflow.agents import runtime as shared_runtime
from deerflow.agents.middlewares.summarization_middleware import AgentBaseSummarizationMiddleware
from deerflow.config.runtime_paths import project_root
from deerflow.runtime.user_context import reset_current_user, set_current_user


class ExpertModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        assert {tool.name for tool in tools} == {
            "ndt_action", "search_public_knowledge", "search_private_knowledge",
            "read_public_evidence", "read_private_evidence",
            "search_public_standards", "search_private_standards",
            "read_public_standard", "read_private_standard",
        }
        return self


def test_real_expert_scheduler_scope_and_trace(ndt, monkeypatch):
    from app.ndt import experts

    # conftest pre-mocks the executor for legacy imports; this check needs real execution.
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor")
    executor = importlib.import_module("deerflow.subagents.executor")
    for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
        monkeypatch.setattr(experts, name, getattr(executor, name))

    model = ExpertModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "project"}}, "id": "facts"}]),
            AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "delegate", "expert": "ndt-report-writer", "task": "forbidden"}}, "id": "nested"}]),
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
@pytest.mark.parametrize("mode,label", [("qa", "标准与专业问答"), ("plan", "检测方案编写"), ("analysis", "数据校验与结果解释"), ("report", "报告草稿编写与复核")])
def test_modes_and_server_delegation_switch(ndt, monkeypatch, enabled, mode, label):
    from deerflow.config.agents_config import AgentConfig

    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda owner: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: "model")
    summary_model = FakeMessagesListChatModel(responses=[])
    monkeypatch.setattr(shared_runtime, "create_chat_model", lambda **kwargs: summary_model)
    monkeypatch.setattr(agent, "create_agent", lambda **kwargs: kwargs)
    app_config = _make_app_config([_make_model("test", supports_thinking=False)])
    app_config.subagents.enabled = enabled
    graph = agent.make_ndt_agent({"context": {"project_id": "ndt-project", "thread_id": "thread-a", "ndt_mode": mode, "subagent_enabled": True}}, app_config=app_config)
    assert label in graph["system_prompt"]
    assert ("ndt-plan-engineer" in graph["system_prompt"]) is enabled
    assert {tool.name for tool in graph["tools"]} == {"ndt_action", "ask_clarification", "read_knowledge_handoff"}
    summary = next(item for item in graph["middleware"] if isinstance(item, AgentBaseSummarizationMiddleware))
    research = next(item for item in graph["middleware"] if isinstance(item, ResearchMiddleware))
    assert summary._summary_model.bound is summary_model
    assert summary._async_model_call.__self__ is research.run
    assert callable(summary.input_budget_check)
    scope = next(item for item in graph["middleware"] if isinstance(item, agent.NdtScopeMiddleware))
    assert scope.may_summarize is summary.input_budget_check
