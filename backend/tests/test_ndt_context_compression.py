"""Offline checks for NDT history compression and its delivery boundaries."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage
from langchain_core.tools import StructuredTool

from app.ndt import agent
from deerflow.agents import runtime as shared_runtime
from deerflow.agents.middlewares.summarization_middleware import AgentBaseSummarizationMiddleware
from deerflow.config.agents_config import AgentConfig
from deerflow.config.app_config import AppConfig
from deerflow.config.model_config import ModelConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.config.summarization_config import ContextSize, SummarizationConfig


def _app_config():
    config = AppConfig(
        models=[ModelConfig(name="offline", model="offline", use="langchain_openai:ChatOpenAI")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        summarization=SummarizationConfig(
            enabled=True,
            trigger=ContextSize(type="messages", value=10),
            keep=ContextSize(type="messages", value=4),
            trim_tokens_to_summarize=None,
        ),
    )
    config.subagents.enabled = False
    return config


def _history():
    messages = []
    for index in range(8):
        messages.extend(
            [
                HumanMessage(content=f"Earlier requirement {index}", id=f"old-user-{index}"),
                AIMessage(content=f"Earlier answer {index}", id=f"old-answer-{index}"),
            ]
        )
    return messages


def _middleware():
    return AgentBaseSummarizationMiddleware(
        FakeMessagesListChatModel(responses=[AIMessage(content="Earlier work and outstanding requirements.")]),
        trigger=("messages", 10),
        keep=("messages", 4),
        trim_tokens_to_summarize=None,
        preserve_current_turn=True,
    )


def _runtime():
    return SimpleNamespace(context={"thread_id": "offline-thread", "agent_name": "ndt"})


def _apply_compression(update):
    assert isinstance(update["messages"][0], RemoveMessage)
    return update["messages"][1:]


def test_factory_passes_explicit_null_and_preserves_current_turn(monkeypatch):
    monkeypatch.setattr(shared_runtime, "create_chat_model", lambda **kwargs: FakeMessagesListChatModel(responses=[]))
    middleware = shared_runtime._create_summarization_middleware(
        app_config=_app_config(),
        memory_enabled=False,
        preserve_current_turn=True,
    )
    assert middleware.trim_tokens_to_summarize is None
    history = _history()
    messages = history + [HumanMessage(content="Current requirement", id="current-user")]
    messages.extend(AIMessage(content=f"Current step {index}", id=f"step-{index}") for index in range(8))
    messages.append(HumanMessage(content="Internal stage instruction", name="stage_authorization", id="stage"))
    messages.append(HumanMessage(content="Hidden reminder", id="hidden", additional_kwargs={"hide_from_ui": True}))
    assert middleware._determine_cutoff_index(messages) == len(history)


def test_shipped_configuration_uses_full_request_budget(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    shipped = yaml.safe_load((root / "config.example.yaml").read_text(encoding="utf-8"))
    config = _app_config()
    config.summarization = SummarizationConfig.model_validate(shipped["summarization"])
    monkeypatch.setattr(shared_runtime, "create_chat_model", lambda **kwargs: FakeMessagesListChatModel(responses=[]))
    middleware = shared_runtime._create_summarization_middleware(app_config=config, memory_enabled=False, preserve_current_turn=True)
    assert middleware is not None
    from deerflow.agents.context_budget import bind_input_budget
    from deerflow.config.memory_config import MemoryEngineeringConfig
    bind_input_budget(middleware, FakeMessagesListChatModel(responses=[]), MemoryEngineeringConfig(), "rules", [])
    assert not middleware.input_budget_check([HumanMessage(content="short") for _ in range(50)])
    assert middleware.input_budget_check([HumanMessage(content="x" * 212677)])
    assert middleware.keep == ("messages", 20)
    assert middleware.trim_tokens_to_summarize is None


def test_explicit_trigger_compresses_previous_turns_and_does_not_resummarize_internal_context():
    middleware = _middleware()
    current = [HumanMessage(content="Current requirement", id="current-user")]
    for index in range(12):
        current.append(AIMessage(content=f"Current step {index}", id=f"current-answer-{index}"))
    messages = _history() + current
    update = middleware.before_model({"messages": messages}, _runtime())
    compressed = _apply_compression(update)
    assert compressed[0].name == "summary"
    assert "Earlier work" in compressed[0].content
    assert compressed[1:] == current
    assert not any(message.id == "old-user-0" for message in compressed)
    assert middleware.before_model({"messages": compressed}, _runtime()) is None


@pytest.mark.parametrize("delivered", [False, True])
def test_compression_preserves_entire_current_tool_turn_and_formal_draft_gate(delivered):
    middleware = _middleware()
    current = [HumanMessage(content="请编写一份正式检测报告。", id="current-user")]
    document = ':::ndt-document{kind="report"}\n正式检测报告正文\n:::'
    for index in range(15):
        call_id = f"current-call-{index}"
        action = {"operation": "delegate_temporary", "role": "报告起草", "task": current[0].text, "user_goal_ids": ["g1"]}
        current.extend(
            [
                AIMessage(
                    content="",
                    id=f"current-ai-{index}",
                    tool_calls=[
                        {
                            "name": "ndt_action",
                            "args": {"action": action},
                            "id": call_id,
                        }
                    ],
                ),
                ToolMessage(
                    name="ndt_action",
                    tool_call_id=call_id,
                    id=f"current-tool-{index}",
                    content=json.dumps(
                        {
                            "state": "succeeded" if delivered else "failed",
                            "data": {
                                "execution_status": "completed" if delivered else "failed",
                                "answer": document if delivered else "",
                                "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1"},
                            },
                        }
                    ),
                ),
            ]
        )
    compressed = _apply_compression(middleware.before_model({"messages": _history() + current}, _runtime()))
    assert compressed[-len(current) :] == current
    tool = StructuredTool.from_function(lambda action: action, name="ndt_action", description="Offline NDT action")
    declaration = AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "review", "args": {
        "kind": "formal_document", "answer": document, "source_call_ids": [call_id]}}])

    async def handler(request):
        return ModelResponse(result=[declaration])

    async def review():
        gate = agent.FormalDraftDelegationMiddleware()
        async def execute(_):
            return current[-1]
        await gate.awrap_tool_call(SimpleNamespace(tool_call=current[-2].tool_calls[0],
            state={"messages": compressed[:-1]}), execute)
        return (await gate.awrap_model_call(ModelRequest(model=None, messages=compressed,
            tools=[tool], state={"messages": compressed}), handler)).result[-1]

    result = asyncio.run(review())
    if delivered:
        assert result.content == document
        assert result.additional_kwargs["ndt_delivery"]["source_call_ids"] == [call_id]
    else:
        assert result.additional_kwargs["delegation_delivery_gated"] is True
        assert result.content != document


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("failure", ["error", "empty", "trimmed_empty"])
def test_failed_or_empty_summary_keeps_original_history(monkeypatch, mode, failure):
    middleware = _middleware()
    original = _history() + [HumanMessage(content="Current request", id="current-user")]
    snapshot = [message.model_dump() for message in original]
    response = AIMessage(content="" if failure == "empty" else "unused")
    problem = RuntimeError("offline summary failed") if failure == "error" else None
    middleware._summary_model = SimpleNamespace(
        invoke=Mock(return_value=response, side_effect=problem),
        ainvoke=AsyncMock(return_value=response, side_effect=problem),
    )
    if failure == "trimmed_empty":
        monkeypatch.setattr(middleware, "_trim_messages_for_summary", lambda messages: [])
    with pytest.raises((RuntimeError, ValueError)):
        if mode == "async":
            asyncio.run(middleware.abefore_model({"messages": original}, _runtime()))
        else:
            middleware.before_model({"messages": original}, _runtime())
    assert [message.model_dump() for message in original] == snapshot


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "metadata_source,field,reason",
    [
        ("response_metadata", "finish_reason", "length"),
        ("additional_kwargs", "stop_reason", "max_tokens"),
        ("response_metadata", "finish_reason", "error"),
        ("additional_kwargs", "finish_reason", "incomplete"),
        ("response_metadata", "finish_reason", "tool_calls"),
        ("additional_kwargs", "finish_reason", "content_filter"),
        ("response_metadata", "stop_reason", "refusal"),
        ("response_metadata", "finish_reason", "SAFETY"),
        ("additional_kwargs", "finish_reason", "BLOCKLIST"),
        ("response_metadata", "finish_reason", "PROHIBITED_CONTENT"),
        ("additional_kwargs", "finish_reason", "SPII"),
        ("response_metadata", "finish_reason", "RECITATION"),
        ("additional_kwargs", "finish_reason", "IMAGE_SAFETY"),
        ("response_metadata", "finish_reason", "IMAGE_PROHIBITED_CONTENT"),
        ("additional_kwargs", "finish_reason", "IMAGE_RECITATION"),
    ],
)
def test_incomplete_or_safety_stopped_nonempty_summary_keeps_history(mode, metadata_source, field, reason):
    middleware = _middleware()
    original = _history() + [HumanMessage(content="Current request", id="current-user")]
    snapshot = [message.model_dump() for message in original]
    response = AIMessage(content="This partial summary must never replace the conversation.", **{metadata_source: {field: reason}})
    middleware._summary_model = SimpleNamespace(
        invoke=Mock(return_value=response),
        ainvoke=AsyncMock(return_value=response),
    )
    with pytest.raises(ValueError, match="complete summary"):
        if mode == "async":
            asyncio.run(middleware.abefore_model({"messages": original}, _runtime()))
        else:
            middleware.before_model({"messages": original}, _runtime())
    assert [message.model_dump() for message in original] == snapshot


@pytest.mark.parametrize("project_id", ["", "project-offline"])
def test_ndt_main_graphs_wire_compression_with_correct_memory_scope(monkeypatch, project_id):
    config = _app_config()
    model = FakeMessagesListChatModel(responses=[])
    monkeypatch.setattr(agent, "get_session_factory", lambda: object())
    monkeypatch.setattr(agent, "make_project_store", lambda owner: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *args, **kwargs: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "load_agent_soul", lambda *args, **kwargs: "Offline NDT orchestrator")
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(shared_runtime, "create_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(agent, "build_ndt_orchestrator", lambda **kwargs: kwargs)
    graph = agent.make_ndt_agent(
        {
            "context": {
                "project_id": project_id,
                "thread_id": "thread-offline",
                "subagent_enabled": False,
            }
        },
        app_config=config,
    )
    compression = [item for item in graph["middleware"] if isinstance(item, AgentBaseSummarizationMiddleware)]
    assert len(compression) == 1
    assert compression[0].trim_tokens_to_summarize is None
    assert bool(compression[0]._before_summarization_hooks) is bool(project_id)
    history = _history()
    messages = history + [HumanMessage(content="Current request", id="current-user")]
    messages.extend(AIMessage(content=f"Current step {index}", id=f"step-{index}") for index in range(8))
    assert compression[0]._determine_cutoff_index(messages) == len(history)
