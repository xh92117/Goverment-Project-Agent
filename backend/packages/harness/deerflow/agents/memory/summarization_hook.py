"""Hooks fired before summarization removes messages from state."""

from __future__ import annotations

from deerflow.agents.memory.message_processing import detect_correction, detect_reinforcement, filter_messages_for_memory
from deerflow.agents.memory.project import PROJECT_SCOPED_AGENTS
from deerflow.agents.memory.queue import get_memory_queue
from deerflow.agents.middlewares.summarization_middleware import SummarizationEvent
from deerflow.config.memory_config import get_memory_config
from deerflow.runtime.user_context import resolve_runtime_user_id


def memory_flush_hook(event: SummarizationEvent, *, memory_scope: dict | None = None) -> None:
    """Flush messages about to be summarized into the memory queue."""
    scope = memory_scope or {}
    thread_id = scope.get("thread_id") or event.thread_id
    if not get_memory_config().enabled or not thread_id:
        return

    filtered_messages = filter_messages_for_memory(list(event.messages_to_summarize))
    user_messages = [message for message in filtered_messages if getattr(message, "type", None) == "human"]
    assistant_messages = [message for message in filtered_messages if getattr(message, "type", None) == "ai"]
    if not user_messages or not assistant_messages:
        return

    correction_detected = detect_correction(filtered_messages)
    reinforcement_detected = not correction_detected and detect_reinforcement(filtered_messages)
    user_id = scope.get("user_id") or resolve_runtime_user_id(event.runtime)
    context = {**(event.runtime.context if isinstance(event.runtime.context, dict) else {}), **scope}
    agent_name = scope.get("agent_name") or event.agent_name
    project_id = str(context.get("project_id") or "").strip() or None
    if agent_name in PROJECT_SCOPED_AGENTS and project_id is None:
        return
    queue = get_memory_queue()
    queue.add_nowait(
        thread_id=thread_id,
        messages=filtered_messages,
        agent_name=agent_name,
        user_id=user_id,
        correction_detected=correction_detected,
        reinforcement_detected=reinforcement_detected,
        project_id=project_id,
        applicant_id=context.get("applicant_id") or "default",
    )
