"""Middleware for logging token usage and annotating step attribution."""

from __future__ import annotations

import copy
import logging
from collections import defaultdict
from dataclasses import replace
from typing import Any, override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.todo import Todo
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.runtime import Runtime
from langgraph.types import Command

logger = logging.getLogger(__name__)

TOKEN_USAGE_ATTRIBUTION_KEY = "token_usage_attribution"
SUBAGENT_TOKEN_USAGE_KEY = "subagent_token_usage"
SUBAGENT_TOKEN_USAGE_BY_CALL_KEY = "subagent_token_usage_by_call"
_TOKEN_KEYS = ("input_tokens", "output_tokens", "total_tokens")


def _valid_usage(usage: Any) -> bool:
    if not isinstance(usage, dict) or any(type(usage.get(key)) is not int or usage[key] < 0 for key in _TOKEN_KEYS):
        return False
    by_model = usage.get("by_model", {})
    return isinstance(by_model, dict) and all(
        isinstance(model, str) and isinstance(tokens, dict)
        and all(type(tokens.get(key)) is int and tokens[key] >= 0 for key in _TOKEN_KEYS)
        for model, tokens in by_model.items()
    )


def _usage_from_tool_message(message: ToolMessage) -> dict | None:
    carrier = message.artifact if isinstance(message.artifact, dict) and SUBAGENT_TOKEN_USAGE_KEY in message.artifact else message.additional_kwargs
    receipt = carrier.get(SUBAGENT_TOKEN_USAGE_KEY)
    if isinstance(receipt, dict) and type(receipt.get("version")) is int and receipt["version"] == 1 and _valid_usage(receipt.get("usage")):
        return receipt["usage"]
    return None


def _attach_subagent_usage(output: Any, tool_call_id: str, usage: dict) -> Any:
    if not usage:
        return output
    if isinstance(output, ToolMessage) and output.tool_call_id == tool_call_id:
        receipt = {"version": 1, "usage": copy.deepcopy(usage)}
        if output.artifact is None or isinstance(output.artifact, dict):
            return output.model_copy(update={"artifact": {**(output.artifact or {}), SUBAGENT_TOKEN_USAGE_KEY: receipt}})
        # Preserve non-dictionary artifacts exactly; ToolMessage's extra metadata
        # is also omitted by the installed providers' request serializers.
        return output.model_copy(update={"additional_kwargs": {**output.additional_kwargs, SUBAGENT_TOKEN_USAGE_KEY: receipt}})
    if isinstance(output, Command) and isinstance(output.update, dict):
        messages = output.update.get("messages")
        if isinstance(messages, list):
            return replace(output, update={**output.update, "messages": [_attach_subagent_usage(message, tool_call_id, usage) for message in messages]})
    return output


def _string_arg(value: Any) -> str | None:
    if isinstance(value, str):
        normalized = value.strip()
        return normalized or None
    return None


def _normalize_todos(value: Any) -> list[Todo]:
    if not isinstance(value, list):
        return []

    normalized: list[Todo] = []
    for item in value:
        if not isinstance(item, dict):
            continue

        todo: Todo = {}
        content = _string_arg(item.get("content"))
        status = item.get("status")

        if content is not None:
            todo["content"] = content
        if status in {"pending", "in_progress", "completed"}:
            todo["status"] = status

        normalized.append(todo)

    return normalized


def _todo_action_kind(previous: Todo | None, current: Todo) -> str:
    status = current.get("status")
    previous_content = previous.get("content") if previous else None
    current_content = current.get("content")

    if previous is None:
        if status == "completed":
            return "todo_complete"
        if status == "in_progress":
            return "todo_start"
        return "todo_update"

    if previous_content != current_content:
        return "todo_update"

    if status == "completed":
        return "todo_complete"
    if status == "in_progress":
        return "todo_start"
    return "todo_update"


def _build_todo_actions(previous_todos: list[Todo], next_todos: list[Todo]) -> list[dict[str, Any]]:
    # This is the single source of truth for precise write_todos token
    # attribution. The frontend intentionally falls back to a generic
    # "Update to-do list" label when this metadata is missing or malformed.
    previous_by_content: dict[str, list[tuple[int, Todo]]] = defaultdict(list)
    matched_previous_indices: set[int] = set()

    for index, todo in enumerate(previous_todos):
        content = todo.get("content")
        if isinstance(content, str) and content:
            previous_by_content[content].append((index, todo))

    actions: list[dict[str, Any]] = []

    for index, todo in enumerate(next_todos):
        content = todo.get("content")
        if not isinstance(content, str) or not content:
            continue

        previous_match: Todo | None = None
        content_matches = previous_by_content.get(content)
        if content_matches:
            while content_matches and content_matches[0][0] in matched_previous_indices:
                content_matches.pop(0)
            if content_matches:
                previous_index, previous_match = content_matches.pop(0)
                matched_previous_indices.add(previous_index)

        if previous_match is None and index < len(previous_todos) and index not in matched_previous_indices:
            previous_match = previous_todos[index]
            matched_previous_indices.add(index)

        if previous_match is not None:
            previous_content = previous_match.get("content")
            previous_status = previous_match.get("status")
            if previous_content == content and previous_status == todo.get("status"):
                continue

        actions.append(
            {
                "kind": _todo_action_kind(previous_match, todo),
                "content": content,
            }
        )

    for index, todo in enumerate(previous_todos):
        if index in matched_previous_indices:
            continue

        content = todo.get("content")
        if not isinstance(content, str) or not content:
            continue

        actions.append(
            {
                "kind": "todo_remove",
                "content": content,
            }
        )

    return actions


def _describe_tool_call(tool_call: dict[str, Any], todos: list[Todo]) -> list[dict[str, Any]]:
    name = _string_arg(tool_call.get("name")) or "unknown"
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    tool_call_id = _string_arg(tool_call.get("id"))

    if name == "write_todos":
        next_todos = _normalize_todos(args.get("todos"))
        actions = _build_todo_actions(todos, next_todos)
        if not actions:
            return [
                {
                    "kind": "tool",
                    "tool_name": name,
                    "tool_call_id": tool_call_id,
                }
            ]
        return [
            {
                **action,
                "tool_call_id": tool_call_id,
            }
            for action in actions
        ]

    if name == "task":
        return [
            {
                "kind": "subagent",
                "description": _string_arg(args.get("description")),
                "subagent_type": _string_arg(args.get("subagent_type")),
                "tool_call_id": tool_call_id,
            }
        ]

    if name in {"web_search", "image_search"}:
        query = _string_arg(args.get("query"))
        return [
            {
                "kind": "search",
                "tool_name": name,
                "query": query,
                "tool_call_id": tool_call_id,
            }
        ]

    if name == "present_files":
        return [
            {
                "kind": "present_files",
                "tool_call_id": tool_call_id,
            }
        ]

    if name == "ask_clarification":
        return [
            {
                "kind": "clarification",
                "tool_call_id": tool_call_id,
            }
        ]

    return [
        {
            "kind": "tool",
            "tool_name": name,
            "description": _string_arg(args.get("description")),
            "tool_call_id": tool_call_id,
        }
    ]


def _infer_step_kind(message: AIMessage, actions: list[dict[str, Any]]) -> str:
    if actions:
        first_kind = actions[0].get("kind")
        if len(actions) == 1 and first_kind in {"todo_start", "todo_complete", "todo_update", "todo_remove"}:
            return "todo_update"
        if len(actions) == 1 and first_kind == "subagent":
            return "subagent_dispatch"
        return "tool_batch"

    if message.content:
        return "final_answer"
    return "thinking"


def _build_attribution(message: AIMessage, todos: list[Todo]) -> dict[str, Any]:
    tool_calls = getattr(message, "tool_calls", None) or []
    actions: list[dict[str, Any]] = []
    current_todos = list(todos)

    for raw_tool_call in tool_calls:
        if not isinstance(raw_tool_call, dict):
            continue

        described_actions = _describe_tool_call(raw_tool_call, current_todos)
        actions.extend(described_actions)

        if raw_tool_call.get("name") == "write_todos":
            args = raw_tool_call.get("args") if isinstance(raw_tool_call.get("args"), dict) else {}
            current_todos = _normalize_todos(args.get("todos"))

    tool_call_ids: list[str] = []
    for tool_call in tool_calls:
        if not isinstance(tool_call, dict):
            continue

        tool_call_id = _string_arg(tool_call.get("id"))
        if tool_call_id is not None:
            tool_call_ids.append(tool_call_id)

    return {
        # Schema changes should remain additive where possible so older
        # frontends can ignore unknown fields and fall back safely.
        "version": 1,
        "kind": _infer_step_kind(message, actions),
        "shared_attribution": len(actions) > 1,
        "tool_call_ids": tool_call_ids,
        "actions": actions,
    }


class TokenUsageMiddleware(AgentMiddleware):
    """Logs token usage from model responses and annotates the AI step."""

    @override
    def wrap_tool_call(self, request, handler):
        from deerflow.tools.builtins.task_tool import capture_subagent_usage, snapshot_subagent_usage

        call_id = request.tool_call["id"]
        with capture_subagent_usage(call_id) as usage:
            output = handler(request)
        return _attach_subagent_usage(output, call_id, snapshot_subagent_usage(usage))

    @override
    async def awrap_tool_call(self, request, handler):
        from deerflow.tools.builtins.task_tool import capture_subagent_usage, snapshot_subagent_usage

        call_id = request.tool_call["id"]
        with capture_subagent_usage(call_id) as usage:
            output = await handler(request)
        return _attach_subagent_usage(output, call_id, snapshot_subagent_usage(usage))

    def _apply(self, state: AgentState, *, allow_legacy_cache: bool = True) -> dict | None:
        messages = state.get("messages", [])
        if not messages:
            return None

        # Tool receipts survive process restarts with the result checkpoint.
        # The applied snapshot and counters share one AIMessage state update, so
        # a rejected commit can replay it and a committed replay adds no tokens.
        state_updates: dict[int, AIMessage] = {}
        dispatches: dict[str, int] = {}
        for idx, message in enumerate(messages):
            if isinstance(message, AIMessage):
                for call in message.tool_calls:
                    if call.get("id"):
                        dispatches[call["id"]] = idx
                continue
            if not isinstance(message, ToolMessage) or message.tool_call_id not in dispatches:
                continue
            subagent_usage = _usage_from_tool_message(message)
            if subagent_usage is None and allow_legacy_cache:
                from deerflow.tools.builtins.task_tool import peek_cached_subagent_usage

                subagent_usage = peek_cached_subagent_usage(message.tool_call_id)
            if not subagent_usage:
                continue
            dispatch_idx = dispatches[message.tool_call_id]
            candidate = state_updates.get(dispatch_idx, messages[dispatch_idx])
            additional_kwargs = dict(candidate.additional_kwargs)
            applied = dict(additional_kwargs.get(SUBAGENT_TOKEN_USAGE_BY_CALL_KEY, {}))
            previous_usage = applied.get(message.tool_call_id, {})
            if previous_usage == subagent_usage:
                continue
            previous = candidate.usage_metadata or {}
            merged = {**previous, **{
                key: previous.get(key, 0) + subagent_usage[key] - previous_usage.get(key, 0)
                for key in _TOKEN_KEYS
            }}
            if subagent_usage.get("by_model") or previous_usage.get("by_model"):
                by_model = {model: dict(tokens) for model, tokens in additional_kwargs.get("subagent_token_usage_by_model", {}).items()}
                for model in subagent_usage.get("by_model", {}).keys() | previous_usage.get("by_model", {}).keys():
                    entry = by_model.setdefault(model, dict.fromkeys(_TOKEN_KEYS, 0))
                    for key in _TOKEN_KEYS:
                        entry[key] += subagent_usage.get("by_model", {}).get(model, {}).get(key, 0) - previous_usage.get("by_model", {}).get(model, {}).get(key, 0)
                additional_kwargs["subagent_token_usage_by_model"] = by_model
            applied[message.tool_call_id] = copy.deepcopy(subagent_usage)
            additional_kwargs[SUBAGENT_TOKEN_USAGE_BY_CALL_KEY] = applied
            state_updates[dispatch_idx] = candidate.model_copy(update={"usage_metadata": merged, "additional_kwargs": additional_kwargs})

        last = messages[-1]
        if not isinstance(last, AIMessage):
            if state_updates:
                return {"messages": [state_updates[idx] for idx in sorted(state_updates)]}
            return None

        usage = getattr(last, "usage_metadata", None)
        if usage:
            input_token_details = usage.get("input_token_details") or {}
            output_token_details = usage.get("output_token_details") or {}
            detail_parts = []
            if input_token_details:
                detail_parts.append(f"input_token_details={input_token_details}")
            if output_token_details:
                detail_parts.append(f"output_token_details={output_token_details}")
            detail_suffix = f" {' '.join(detail_parts)}" if detail_parts else ""
            logger.info(
                "LLM token usage: input=%s output=%s total=%s%s",
                usage.get("input_tokens", "?"),
                usage.get("output_tokens", "?"),
                usage.get("total_tokens", "?"),
                detail_suffix,
            )

        todos = state.get("todos") or []
        attribution = _build_attribution(last, todos if isinstance(todos, list) else [])
        additional_kwargs = dict(getattr(last, "additional_kwargs", {}) or {})

        if additional_kwargs.get(TOKEN_USAGE_ATTRIBUTION_KEY) == attribution:
            return {"messages": [state_updates[idx] for idx in sorted(state_updates)]} if state_updates else None

        additional_kwargs[TOKEN_USAGE_ATTRIBUTION_KEY] = attribution
        updated_msg = last.model_copy(update={"additional_kwargs": additional_kwargs})
        state_updates[len(messages) - 1] = updated_msg
        return {"messages": [state_updates[idx] for idx in sorted(state_updates)]}

    @override
    def after_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        return self._apply(state, allow_legacy_cache=False)

    @override
    async def aafter_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        return self._apply(state, allow_legacy_cache=False)
