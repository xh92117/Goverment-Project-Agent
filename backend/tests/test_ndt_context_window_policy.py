"""Offline checks for model windows and the full-request 85% compaction boundary."""
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError

from deerflow.agents.context_budget import available_input, bind_input_budget, context_budget
from deerflow.agents.middlewares.summarization_middleware import AgentBaseSummarizationMiddleware
from deerflow.config.memory_config import MemoryEngineeringConfig
from test_ndt_context_budget_regression import OfflineModel


def test_default_window_reserves_and_smaller_provider_profile():
    limits = MemoryEngineeringConfig()
    assert limits.max_input_tokens == 272000
    assert available_input(SimpleNamespace(), limits) == 250208
    assert available_input(SimpleNamespace(profile={"max_input_tokens": 128000}), limits) == 106208
    assert available_input(SimpleNamespace(max_tokens=16384), limits) == 242016


def test_model_window_override_preserves_reserves_and_provider_cap():
    limits = MemoryEngineeringConfig(model_context_windows={"deepseek-v4-flash": 1048576, "deepseek-v4-pro": 1048576})
    assert available_input(SimpleNamespace(model_name="deepseek-v4-flash"), limits) == 1026784
    assert available_input(SimpleNamespace(model="deepseek-v4-pro"), limits) == 1026784
    assert available_input(SimpleNamespace(model_name="qwen-plus"), limits) == 250208
    smaller_profile = SimpleNamespace(model_name="deepseek-v4-pro", profile={"max_input_tokens": 512000}, max_tokens=16384)
    assert available_input(smaller_profile, limits) == 482016


def test_model_window_must_accommodate_reserves():
    with pytest.raises(ValidationError, match="Context window for deepseek-v4-pro"):
        MemoryEngineeringConfig(model_context_windows={"deepseek-v4-pro": 8192})


def test_ndt_factory_does_not_resolve_legacy_fraction_on_unknown_summary_model(monkeypatch):
    from deerflow.agents import runtime
    from deerflow.config.summarization_config import ContextSize
    from test_ndt_context_compression import _app_config
    config = _app_config()
    config.summarization.trigger = ContextSize(type="fraction", value=0.8)
    monkeypatch.setattr(runtime, "create_chat_model", lambda **kwargs: OfflineModel(responses=[]))
    summary = runtime._create_summarization_middleware(app_config=config, memory_enabled=False, preserve_current_turn=True)
    assert summary is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("used,compact", [(212676, False), (212677, True)])
async def test_complete_input_boundary_replaces_legacy_trigger(used, compact):
    model = OfflineModel(responses=[AIMessage("old constraints preserved")])
    limits = MemoryEngineeringConfig()
    archived = []
    async def archive(event):
        archived.extend(event.messages_to_summarize)
        return True
    summary = AgentBaseSummarizationMiddleware(model=model, trigger=("tokens", 1),
        keep=("messages", 20), preserve_current_turn=True, trim_tokens_to_summarize=None,
        archive_before_summarization=archive, summary_prompt="{messages}", summary_input_bytes_limit=250208)
    prompt = "Preserve system rules"
    bind_input_budget(summary, model, limits, prompt, [])
    current = HumanMessage("current request", id="current")
    messages = [HumanMessage("", id="old"), current]
    from langchain_core.messages import SystemMessage
    overhead = context_budget(model, limits, messages, SystemMessage(prompt))["used_tokens"]
    messages[0].content = "x" * (used - overhead)
    budget = context_budget(model, limits, messages, SystemMessage(prompt))
    assert budget["used_tokens"] == used
    assert budget["compression_threshold_percent"] == 85
    update = await summary.abefore_model({"messages": messages}, SimpleNamespace(context={}))
    if compact:
        assert update and current in update["messages"]
        assert messages[0] in archived
        assert update["messages"][1].name == "summary"
    else:
        assert update is None and not archived


@pytest.mark.asyncio
async def test_short_history_is_not_compacted_at_fifty_messages():
    model = OfflineModel(responses=[AIMessage("unused")])
    summary = AgentBaseSummarizationMiddleware(model=model, trigger=("messages", 50),
        keep=("messages", 20), preserve_current_turn=True)
    bind_input_budget(summary, model, MemoryEngineeringConfig(), "system rules", [])
    messages = [HumanMessage("short", id=f"old-{i}") for i in range(60)]
    assert await summary.abefore_model({"messages": messages}, SimpleNamespace(context={})) is None


def test_injection_allowance_is_included_in_pressure_check():
    from langchain_core.messages import SystemMessage
    model = OfflineModel(responses=[])
    limits = MemoryEngineeringConfig()
    messages = [HumanMessage("request")]
    used = context_budget(model, limits, messages, SystemMessage("rules"))["used_tokens"]
    summary = SimpleNamespace()
    bind_input_budget(summary, model, limits, "rules", [], injection_allowance=212676-used)
    assert not summary.input_budget_check(messages)
    bind_input_budget(summary, model, limits, "rules", [], injection_allowance=212677-used)
    assert summary.input_budget_check(messages)
