"""Bounded legacy cache and request-local tool usage delivery contracts."""

import asyncio
from importlib import import_module
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from deerflow.agents.context_budget import input_payload
from deerflow.agents.middlewares.token_usage_middleware import TokenUsageMiddleware

tasks = import_module("deerflow.tools.builtins.task_tool")


def tokens(input_count=10, output_count=2, model=None):
    usage = {"input_tokens": input_count, "output_tokens": output_count, "total_tokens": input_count + output_count}
    return {**usage, **({"by_model": {model: dict(usage)}} if model else {})}


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    monkeypatch.setattr(tasks, "_subagent_usage_cache", {})
    monkeypatch.setattr(tasks, "_subagent_usage_cached_at", {})


def request(call_id="call"):
    return SimpleNamespace(tool_call={"id": call_id})


def test_cache_peek_does_not_consume_and_copies_model_buckets():
    tasks._cache_subagent_usage("call", tokens(model="child"))
    first = tasks.peek_cached_subagent_usage("call")
    first["by_model"]["child"]["total_tokens"] = 999
    assert tasks.peek_cached_subagent_usage("call") == tokens(model="child")
    assert tasks.pop_cached_subagent_usage("call") == tokens(model="child")
    assert tasks.peek_cached_subagent_usage("call") is None
    assert tasks._subagent_usage_cached_at == {}


def test_idle_cache_usage_expires_without_refresh_on_peek(monkeypatch):
    clock = [1.0]
    monkeypatch.setattr(tasks.time, "monotonic", lambda: clock[0])
    tasks._cache_subagent_usage("call", tokens())
    clock[0] += tasks._SUBAGENT_USAGE_CACHE_TTL_SECONDS - 1
    assert tasks.peek_cached_subagent_usage("call") == tokens()
    clock[0] += 1
    assert tasks.peek_cached_subagent_usage("call") is None
    assert tasks._subagent_usage_cache == tasks._subagent_usage_cached_at == {}


def test_capacity_evicts_oldest_and_refreshes_accumulated_entry(monkeypatch):
    monkeypatch.setattr(tasks, "_SUBAGENT_USAGE_CACHE_MAX_ENTRIES", 2)
    clock = [0.0]
    monkeypatch.setattr(tasks.time, "monotonic", lambda: clock[0])
    for call_id in ("old", "kept", "old", "new"):
        clock[0] += 1
        tasks._cache_subagent_usage(call_id, tokens())
    assert tasks.peek_cached_subagent_usage("kept") is None
    assert tasks.peek_cached_subagent_usage("old") == tokens(20, 4)
    assert len(tasks._subagent_usage_cache) == len(tasks._subagent_usage_cached_at) == 2


def test_nested_capture_restores_parent_and_does_not_use_global_cache():
    with tasks.capture_subagent_usage("parent") as parent:
        tasks._cache_subagent_usage("parent", tokens(model="first"))
        with tasks.capture_subagent_usage("child") as child:
            tasks._cache_subagent_usage("child", tokens(3, 1, "nested"))
        tasks._cache_subagent_usage("parent", tokens(4, 2, "second"))
    assert parent == {"input_tokens": 14, "output_tokens": 4, "total_tokens": 18,
                      "by_model": {"first": tokens(), "second": tokens(4, 2)}}
    assert child == tokens(3, 1, "nested")
    assert tasks._subagent_usage_cache == {}
    assert tasks._subagent_usage_capture.get() is None


def test_capture_ignores_disabled_usage_and_resets_after_cancel():
    with pytest.raises(asyncio.CancelledError), tasks.capture_subagent_usage("call") as usage:
        tasks._cache_subagent_usage("call", tokens(), enabled=False)
        assert usage == {}
        raise asyncio.CancelledError
    assert tasks._subagent_usage_capture.get() is None
    assert tasks._subagent_usage_cache == {}


def test_capture_rejects_mismatching_call_without_cross_scope_fallback():
    with tasks.capture_subagent_usage("call") as usage:
        with pytest.raises(ValueError, match="tool invocation"):
            tasks._cache_subagent_usage("other", tokens())
        assert usage == {}
    assert tasks._subagent_usage_cache == {}


@pytest.mark.parametrize("artifact", [{"existing": "kept"}, "non-dictionary artifact"])
def test_tool_wrapper_preserves_artifact_content_status_and_provider_payload(artifact):
    original = ToolMessage(content="same result", id="result", tool_call_id="call", artifact=artifact,
                           status="error", additional_kwargs={"existing": "metadata"})

    def handler(_):
        tasks._cache_subagent_usage("call", tokens(model="child"))
        return original

    updated = TokenUsageMiddleware().wrap_tool_call(request(), handler)
    assert updated.content == original.content and updated.status == original.status and updated.id == original.id
    assert updated.additional_kwargs["existing"] == "metadata"
    if isinstance(artifact, dict):
        assert updated.artifact["existing"] == artifact["existing"]
        carrier = updated.artifact
    else:
        assert updated.artifact == artifact
        carrier = updated.additional_kwargs
    assert carrier["subagent_token_usage"] == {"version": 1, "usage": tokens(model="child")}
    assert input_payload([updated]) == input_payload([original])
    dispatch = AIMessage(content="", id="dispatch", tool_calls=[{"id": "call", "name": "task", "args": {}}])
    state = {"messages": [dispatch, updated, AIMessage(content="final")]}
    projection = TokenUsageMiddleware().after_model(state, None)["messages"][0]
    assert projection.usage_metadata == tokens()


def test_command_preserves_non_message_updates_and_control_flow():
    other = ToolMessage(content="other", tool_call_id="other", artifact={"untouched": True})
    original = Command(update={"messages": [other, ToolMessage(content="result", tool_call_id="call")], "custom": 42},
                       goto="next", graph=Command.PARENT, resume="resume-value")

    def handler(_):
        tasks._cache_subagent_usage("call", tokens())
        return original

    updated = TokenUsageMiddleware().wrap_tool_call(request(), handler)
    assert updated.goto == original.goto and updated.graph == original.graph and updated.resume == original.resume
    assert updated.update["custom"] == 42 and updated.update["messages"][0] is other
    assert updated.update["messages"][1].artifact["subagent_token_usage"]["usage"] == tokens()
    assert original.update["messages"][1].artifact is None


@pytest.mark.parametrize("output", [Command(update={"custom": 1}, goto="next"), "unchanged"])
def test_wrappers_preserve_other_output_contracts(output):
    def handler(_):
        tasks._cache_subagent_usage("call", tokens())
        return output

    assert TokenUsageMiddleware().wrap_tool_call(request(), handler) is output
    assert tasks._subagent_usage_capture.get() is None
    assert tasks._subagent_usage_cache == {}


def test_legacy_direct_apply_is_repeatable_but_public_hook_never_reads_unscoped_cache():
    tasks._cache_subagent_usage("call", tokens())
    state = {"messages": [AIMessage(content="", id="dispatch", tool_calls=[{"id": "call", "name": "task", "args": {}}]),
                          ToolMessage(content="result", tool_call_id="call"), AIMessage(content="final", id="final")]}
    middleware = TokenUsageMiddleware()
    first = middleware._apply(state)
    assert middleware._apply(state) == first
    assert tasks.peek_cached_subagent_usage("call") == tokens()
    public_updates = middleware.after_model(state, None)["messages"]
    assert all(message.id != "dispatch" for message in public_updates)


@pytest.mark.asyncio
async def test_late_child_context_cannot_change_returned_receipt_or_applied_state():
    release = asyncio.Event()
    late = None

    async def handler(_):
        nonlocal late
        tasks._cache_subagent_usage("call", tokens())

        async def child():
            await release.wait()
            tasks._cache_subagent_usage("call", tokens(100, 20))

        late = asyncio.create_task(child())
        return ToolMessage(content="result", tool_call_id="call")

    middleware = TokenUsageMiddleware()
    result = await middleware.awrap_tool_call(request(), handler)
    state = {"messages": [AIMessage(content="", id="dispatch", tool_calls=[{"id": "call", "name": "task", "args": {}}]),
                          result, AIMessage(content="final", id="final")]}
    projection = middleware.after_model(state, None)
    release.set()
    await late
    assert result.artifact["subagent_token_usage"]["usage"] == tokens()
    assert projection["messages"][0].additional_kwargs["subagent_token_usage_by_call"] == {"call": tokens()}
    assert projection["messages"][0].usage_metadata == tokens()
    assert tasks._subagent_usage_capture.get() is None
    assert tasks._subagent_usage_cache == {}
