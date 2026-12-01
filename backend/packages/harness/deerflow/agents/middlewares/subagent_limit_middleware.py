"""Bound subagent calls per model response without hiding rejected tasks."""

import json
import logging
from collections.abc import Awaitable, Callable
from typing import override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from deerflow.subagents.executor import MAX_CONCURRENT_SUBAGENTS

logger = logging.getLogger(__name__)

# Match the configuration schema, which allows one task per response.
MIN_SUBAGENT_LIMIT = 1
MAX_SUBAGENT_LIMIT = 6


def _clamp_subagent_limit(value: int) -> int:
    """Clamp subagent limit to valid range [1, 6]."""
    return max(MIN_SUBAGENT_LIMIT, min(MAX_SUBAGENT_LIMIT, value))


class SubagentLimitMiddleware(AgentMiddleware[AgentState]):
    """Return a tool error for excess 'task' calls from one model response.

    The AI message stays intact, so every rejected task has a matching
    ToolMessage and the lead can resubmit it in a later turn if needed.

    Args:
        max_concurrent: Maximum number of concurrent subagent calls allowed.
            Defaults to MAX_CONCURRENT_SUBAGENTS (3). Clamped to [1, 6].
    """

    def __init__(self, max_concurrent: int = MAX_CONCURRENT_SUBAGENTS, *, is_delegation=None):
        super().__init__()
        self.max_concurrent = _clamp_subagent_limit(max_concurrent)
        self.is_delegation = is_delegation or (lambda call: call.get("name") == "task")

    def _blocked_message(self, request: ToolCallRequest) -> ToolMessage | None:
        call = request.tool_call
        if not self.is_delegation(call):
            return None
        call_id = str(call.get("id") or "")
        ordinal = None
        for message in reversed(list((request.state or {}).get("messages") or [])):
            if getattr(message, "type", None) != "ai":
                continue
            task_calls = [item for item in (getattr(message, "tool_calls", None) or []) if self.is_delegation(item)]
            ordinal = next((index for index, item in enumerate(task_calls, 1) if call_id and item.get("id") == call_id), None)
            break
        if ordinal is not None and ordinal <= self.max_concurrent:
            return None
        reason = "subagent_response_limit" if ordinal is not None else "subagent_call_unmatched"
        logger.warning("Blocked subagent tool call id=%s reason=%s limit=%s", call_id, reason, self.max_concurrent)
        return ToolMessage(
            content=json.dumps({
                "status": "blocked", "error_code": reason, "tool_call_id": call_id,
                "limit": self.max_concurrent,
                "next_action": "Resubmit this task in a later model response if it is still required.",
            }),
            tool_call_id=call_id or "missing_tool_call_id",
            name=call["name"],
            status="error",
        )

    @override
    def wrap_tool_call(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], ToolMessage | Command]) -> ToolMessage | Command:
        blocked = self._blocked_message(request)
        return blocked if blocked is not None else handler(request)

    @override
    async def awrap_tool_call(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]) -> ToolMessage | Command:
        blocked = self._blocked_message(request)
        return blocked if blocked is not None else await handler(request)
