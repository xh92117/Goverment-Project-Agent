"""Tests for deerflow.models.patched_deepseek.PatchedChatDeepSeek.

Covers:
- LangChain serialization protocol: is_lc_serializable, lc_secrets, to_json
- reasoning_content restoration in _get_request_payload (single and multi-turn)
- Positional fallback when message counts differ
- No-op when no reasoning_content present
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage


def _make_model(model="deepseek-reasoner", **kwargs):
    from deerflow.models.patched_deepseek import PatchedChatDeepSeek

    return PatchedChatDeepSeek(
        model=model,
        api_key="test-key",
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Serialization protocol
# ---------------------------------------------------------------------------


def test_is_lc_serializable_returns_true():
    from deerflow.models.patched_deepseek import PatchedChatDeepSeek

    assert PatchedChatDeepSeek.is_lc_serializable() is True


def test_lc_secrets_contains_api_key_mapping():
    model = _make_model()
    secrets = model.lc_secrets
    assert "api_key" in secrets
    assert secrets["api_key"] == "DEEPSEEK_API_KEY"
    assert "openai_api_key" in secrets


def test_to_json_produces_constructor_type():
    model = _make_model()
    result = model.to_json()
    assert result["type"] == "constructor"
    assert "kwargs" in result


def test_to_json_kwargs_contains_model():
    model = _make_model()
    result = model.to_json()
    assert result["kwargs"]["model_name"] == "deepseek-reasoner"
    assert result["kwargs"]["api_base"] == "https://api.deepseek.com/v1"


def test_to_json_kwargs_contains_custom_api_base():
    model = _make_model(api_base="https://ark.cn-beijing.volces.com/api/v3")
    result = model.to_json()
    assert result["kwargs"]["api_base"] == "https://ark.cn-beijing.volces.com/api/v3"


def test_to_json_api_key_is_masked():
    """api_key must not appear as plain text in the serialized output."""
    model = _make_model()
    result = model.to_json()
    api_key_value = result["kwargs"].get("api_key") or result["kwargs"].get("openai_api_key")
    assert api_key_value is None or isinstance(api_key_value, dict), f"API key must not be plain text, got: {api_key_value!r}"


# ---------------------------------------------------------------------------
# reasoning_content preservation in _get_request_payload
# ---------------------------------------------------------------------------


def _make_payload_message(role: str, content: str | None = None, tool_calls: list | None = None) -> dict:
    msg: dict = {"role": role, "content": content}
    if tool_calls is not None:
        msg["tool_calls"] = tool_calls
    return msg


@pytest.mark.parametrize("choice", ["required", "lookup"])
@pytest.mark.parametrize("model_name, explicit_thinking", [
    ("deepseek-v4-pro", False),
    ("deepseek-v4-pro", True),
    ("deepseek-v4-flash", False),
    ("deepseek-chat", True),
    ("custom-alias", True),
])
def test_forced_tool_choice_disables_thinking_only_for_that_request(choice, model_name, explicit_thinking):
    tool = {"type": "function", "function": {"name": "lookup", "parameters": {}}}
    extra_body = {"provider_option": "kept"}
    if explicit_thinking:
        extra_body["thinking"] = {"type": "enabled"}
    model = _make_model(model_name, extra_body=extra_body)
    messages = [HumanMessage(content="Look up the answer"), AIMessage(content="")]
    forced = model.bind_tools([tool], tool_choice=choice)
    forced_payload = model._get_request_payload(messages, **forced.kwargs)

    assert forced_payload["tool_choice"] == (choice if choice == "required" else {
        "type": "function", "function": {"name": "lookup"},
    })
    assert forced_payload["extra_body"] == {"provider_option": "kept", "thinking": {"type": "disabled"}}
    assert "reasoning_content" not in forced_payload["messages"][1]

    for other_choice in (None, "auto", "none"):
        bound = model.bind_tools([tool], tool_choice=other_choice)
        fallback_payload = model._get_request_payload(messages, **bound.kwargs)
        assert fallback_payload.get("tool_choice") == other_choice
        assert fallback_payload["extra_body"] == extra_body
        assert (fallback_payload["extra_body"].get("thinking") == {"type": "enabled"}) == explicit_thinking
        assert fallback_payload["messages"][1]["reasoning_content"] == ""


def test_plain_chat_stays_non_thinking_until_history_indicates_reasoning():
    model = _make_model("deepseek-chat")
    messages = [HumanMessage(content="lookup"), AIMessage(content="")]
    request = {"tools": [{"type": "function", "function": {"name": "lookup"}}], "tool_choice": "required"}
    assert "extra_body" not in model._get_request_payload(messages, **request)
    messages.append(AIMessage(content="prior", additional_kwargs={"reasoning_content": "saved"}))
    payload = model._get_request_payload(messages, **request)
    assert payload["extra_body"]["thinking"] == {"type": "disabled"}
    assert payload["messages"][-1]["reasoning_content"] == "saved"


def test_alias_capability_is_overridden_by_explicit_non_thinking_request():
    model = _make_model("alias", profile={"reasoning_output": True})
    messages = [HumanMessage(content="lookup"), AIMessage(content="")]
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    automatic = model._get_request_payload(messages, tools=tools)
    assert automatic["messages"][1]["reasoning_content"] == ""
    forced = model._get_request_payload(messages, tools=tools, tool_choice="required")
    assert forced["extra_body"]["thinking"] == {"type": "disabled"}
    disabled = model._get_request_payload(messages, tools=tools, extra_body={"thinking": {"type": "disabled"}})
    assert "reasoning_content" not in disabled["messages"][1]


def test_reasoner_rejects_forced_choice_before_sending_an_unsupported_request():
    model = _make_model("deepseek-reasoner")
    messages = [HumanMessage(content="lookup"), AIMessage(content="")]
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    with pytest.raises(ValueError, match="deepseek-reasoner.*tool_choice"):
        model._get_request_payload(messages, tools=tools, tool_choice="required")
    assert model._get_request_payload(messages, tools=tools)["messages"][1]["reasoning_content"] == ""


@pytest.mark.parametrize("model_name, extra_body, expected_reasoning", [
    ("deepseek-v4-pro", None, ""),
    ("deepseek-v4-pro", {"thinking": {"type": "disabled"}}, None),
    ("deepseek-chat", None, ""),
    ("custom-alias", None, ""),
    ("custom-alias", {"thinking": {"type": "disabled"}}, None),
])
def test_thinking_tool_request_replays_reasoning_after_a_non_thinking_call(model_name, extra_body, expected_reasoning):
    tool = {"type": "function", "function": {"name": "lookup", "parameters": {}}}
    model = _make_model(model_name, extra_body=extra_body)
    messages = [
        HumanMessage(content="Look up the answer"),
        AIMessage(content="Planning the lookup", additional_kwargs={"reasoning_content": "Prior reasoning"}),
        AIMessage(content="", tool_calls=[{"name": "lookup", "args": {}, "id": "lookup-1"}]),
        ToolMessage(content="42", tool_call_id="lookup-1"),
    ]
    automatic = model.bind_tools([tool], tool_choice="auto")
    payload = model._get_request_payload(messages, **automatic.kwargs)
    assert payload.get("extra_body") == extra_body
    assert payload["messages"][1]["reasoning_content"] == "Prior reasoning"
    assert payload["messages"][2].get("reasoning_content") == expected_reasoning
    assert payload["messages"][3]["tool_call_id"] == "lookup-1"


def test_reasoning_content_injected_into_assistant_message():
    """reasoning_content from additional_kwargs is restored in the payload."""
    model = _make_model()

    human = HumanMessage(content="What is 2+2?")
    ai = AIMessage(
        content="4",
        additional_kwargs={"reasoning_content": "Let me think: 2+2=4"},
    )

    base_payload = {
        "messages": [
            _make_payload_message("user", "What is 2+2?"),
            _make_payload_message("assistant", "4"),
        ]
    }

    with patch.object(type(model).__bases__[0], "_get_request_payload", return_value=base_payload):
        with patch.object(model, "_convert_input") as mock_convert:
            mock_convert.return_value = MagicMock(to_messages=lambda: [human, ai])
            payload = model._get_request_payload([human, ai])

    assistant_msg = next(m for m in payload["messages"] if m["role"] == "assistant")
    assert assistant_msg["reasoning_content"] == "Let me think: 2+2=4"


def test_no_reasoning_content_is_noop():
    """Messages without reasoning_content are left unchanged."""
    model = _make_model()

    human = HumanMessage(content="hello")
    ai = AIMessage(content="hi", additional_kwargs={})

    base_payload = {
        "messages": [
            _make_payload_message("user", "hello"),
            _make_payload_message("assistant", "hi"),
        ]
    }

    with patch.object(type(model).__bases__[0], "_get_request_payload", return_value=base_payload):
        with patch.object(model, "_convert_input") as mock_convert:
            mock_convert.return_value = MagicMock(to_messages=lambda: [human, ai])
            payload = model._get_request_payload([human, ai])

    assistant_msg = next(m for m in payload["messages"] if m["role"] == "assistant")
    assert "reasoning_content" not in assistant_msg


def test_reasoning_content_multi_turn():
    """All assistant turns each get their own reasoning_content."""
    model = _make_model()

    human1 = HumanMessage(content="Step 1?")
    ai1 = AIMessage(content="A1", additional_kwargs={"reasoning_content": "Thought1"})
    human2 = HumanMessage(content="Step 2?")
    ai2 = AIMessage(content="A2", additional_kwargs={"reasoning_content": "Thought2"})

    base_payload = {
        "messages": [
            _make_payload_message("user", "Step 1?"),
            _make_payload_message("assistant", "A1"),
            _make_payload_message("user", "Step 2?"),
            _make_payload_message("assistant", "A2"),
        ]
    }

    with patch.object(type(model).__bases__[0], "_get_request_payload", return_value=base_payload):
        with patch.object(model, "_convert_input") as mock_convert:
            mock_convert.return_value = MagicMock(to_messages=lambda: [human1, ai1, human2, ai2])
            payload = model._get_request_payload([human1, ai1, human2, ai2])

    assistant_msgs = [m for m in payload["messages"] if m["role"] == "assistant"]
    assert assistant_msgs[0]["reasoning_content"] == "Thought1"
    assert assistant_msgs[1]["reasoning_content"] == "Thought2"


def test_positional_fallback_when_count_differs():
    """Falls back to positional matching when payload/original message counts differ."""
    model = _make_model()

    human = HumanMessage(content="hi")
    ai = AIMessage(content="hello", additional_kwargs={"reasoning_content": "My reasoning"})

    # Simulate count mismatch: payload has 3 messages, original has 2
    extra_system = _make_payload_message("system", "You are helpful.")
    base_payload = {
        "messages": [
            extra_system,
            _make_payload_message("user", "hi"),
            _make_payload_message("assistant", "hello"),
        ]
    }

    with patch.object(type(model).__bases__[0], "_get_request_payload", return_value=base_payload):
        with patch.object(model, "_convert_input") as mock_convert:
            mock_convert.return_value = MagicMock(to_messages=lambda: [human, ai])
            payload = model._get_request_payload([human, ai])

    assistant_msg = next(m for m in payload["messages"] if m["role"] == "assistant")
    assert assistant_msg["reasoning_content"] == "My reasoning"
