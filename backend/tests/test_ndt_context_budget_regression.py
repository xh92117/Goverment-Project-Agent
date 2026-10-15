"""Offline reproductions of an over-budget meter without the NDT memory rollout."""
from types import SimpleNamespace

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_stage7 import ndt as ndt
from test_ndt_stage4 import gateway as gateway

from app.ndt import agent
from deerflow.agents.context_budget import context_budget
from deerflow.agents.middlewares.summarization_middleware import AgentBaseSummarizationMiddleware


class OfflineModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


@pytest.mark.parametrize("project", ["", "ndt-project"])
def test_input_pressure_bound_even_without_memory_rollout(ndt, monkeypatch, project):
    import deerflow.agents.runtime as runtime
    from deerflow.config.agents_config import AgentConfig
    model = OfflineModel(responses=[AIMessage("offline")])
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda owner: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(runtime, "create_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(agent, "create_agent", lambda **kwargs: kwargs)
    config = _make_app_config([_make_model("test", supports_thinking=False)])
    config.memory.enabled = False
    config.subagents.enabled = False
    config.summarization.enabled = True
    result = agent.make_ndt_agent({"context": {"project_id": project, "thread_id": "thread-a"}}, app_config=config)
    summary = next(item for item in result["middleware"] if isinstance(item, AgentBaseSummarizationMiddleware))
    assert callable(summary.input_budget_check)
    assert summary.input_budget_check([HumanMessage("旧约束" * 30000), HumanMessage("当前问题")])
    assert not summary.input_budget_check([HumanMessage("当前问题")])
    from app.ndt.research import ResearchMiddleware
    research = next(item for item in result["middleware"] if isinstance(item, ResearchMiddleware))
    assert summary._async_model_call.__self__ is research.run
    other = agent.make_ndt_agent({"context": {"project_id": project, "thread_id": "thread-a"}}, app_config=config)
    other_summary = next(item for item in other["middleware"] if isinstance(item, AgentBaseSummarizationMiddleware))
    other_research = next(item for item in other["middleware"] if isinstance(item, ResearchMiddleware))
    assert other_summary._async_model_call.__self__ is other_research.run
    assert other_research.run is not research.run
    assert other_summary is not summary


def test_checkpoint_bookkeeping_is_not_part_of_model_input():
    from langchain_openai import ChatOpenAI
    model = ChatOpenAI(model="offline-unknown", api_key="offline-placeholder")
    limits = SimpleNamespace(max_input_tokens=64000, reserve_output_tokens=8192, safety_margin_tokens=2048)
    plain = AIMessage("同一可见回复")
    decorated = AIMessage("同一可见回复", id="stored-message-id",
        response_metadata={"checkpoint_only": "巨大审计信息" * 10000},
        usage_metadata={"input_tokens": 90000, "output_tokens": 100, "total_tokens": 90100})
    assert context_budget(model, limits, [plain])["used_tokens"] == context_budget(model, limits, [decorated])["used_tokens"]


@pytest.mark.asyncio
async def test_disabled_compaction_reports_why_and_blocks_over_budget_input():
    from deerflow.agents.context_budget import ContextBudgetMiddleware
    from langchain.agents.middleware import ModelRequest
    limits = SimpleNamespace(max_input_tokens=3000, reserve_output_tokens=500, safety_margin_tokens=100)
    middleware = ContextBudgetMiddleware(limits, summarization_enabled=False)
    called = []
    async def handler(request):
        called.append(request)
    request = ModelRequest(model=OfflineModel(responses=[AIMessage("unused")]), messages=[HumanMessage("毫米" * 1000)], tools=[])
    with pytest.raises(RuntimeError, match="自动压缩未开启"):
        await middleware.awrap_model_call(request, handler)
    assert not called


@pytest.mark.asyncio
async def test_memory_disabled_real_model_loop_compacts_on_the_same_budget(monkeypatch):
    from langchain.agents import create_agent
    from deerflow.agents.context_budget import ContextBudgetMiddleware, bind_input_budget
    limits = SimpleNamespace(max_input_tokens=7000, reserve_output_tokens=256, safety_margin_tokens=0)
    lead = OfflineModel(responses=[AIMessage("当前问题已回答")])
    summary = AgentBaseSummarizationMiddleware(model=OfflineModel(responses=[AIMessage("旧约束的摘要")]),
        trigger=("messages", 1000), keep=("messages", 20), trim_tokens_to_summarize=None,
        preserve_current_turn=True, summary_input_bytes_limit=6500, summary_prompt="{messages}")
    bind_input_budget(summary, lead, limits, "保持当前要求", [])
    emitted = []
    monkeypatch.setattr("deerflow.agents.context_budget.emit_context_budget", emitted.append)
    graph = create_agent(lead, middleware=[summary, ContextBudgetMiddleware(limits, summarization_enabled=True)], system_prompt="保持当前要求")
    current = HumanMessage("当前问题", id="current")
    result = await graph.ainvoke({"messages": [*[HumanMessage("旧约束" * 300, id=f"old-{i}") for i in range(4)], current]})
    assert any(message.name == "summary" for message in result["messages"])
    assert current in result["messages"]
    assert emitted and emitted[-1]["used_tokens"] <= emitted[-1]["input_limit"]
    assert emitted[-1]["summarization_enabled"] is True
