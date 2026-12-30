"""Ephemeral context shared by the NDT orchestrator and its workers."""

import asyncio

from langchain_core.messages import HumanMessage

from deerflow.agents.middlewares.dynamic_context_middleware import DynamicContextMiddleware, is_dynamic_context_reminder
from deerflow.agents.middlewares.uploads_middleware import UploadsMiddleware


class NdtDynamicContextMiddleware(DynamicContextMiddleware):
    """One graph per run. Keep reminders out of approval checkpoints and original user turns."""

    def __init__(self, *, app_config, memory_scope, instructions, uploads=False):
        super().__init__(agent_name="ndt", app_config=app_config, memory_scope=memory_scope)
        self.instructions = tuple(note.strip() for note in instructions if note.strip())
        self._reminder = None
        self._uploads = UploadsMiddleware(delegate_only=True) if uploads else None

    def before_agent(self, state, runtime):
        self._reminder = self._build_full_reminder(getattr(runtime, "context", None), instructions=self.instructions)
        return self._uploads.before_agent(state, runtime) if self._uploads else None

    async def abefore_agent(self, state, runtime):
        return await asyncio.to_thread(self.before_agent, state, runtime)

    async def awrap_model_call(self, request, handler):
        # A resumed worker can start at a tool checkpoint, skipping before_agent.
        if self._reminder is None:
            self._reminder = await asyncio.to_thread(
                self._build_full_reminder, getattr(request.runtime, "context", None), instructions=self.instructions
            )
        messages = [m for m in request.messages if not is_dynamic_context_reminder(m)]
        index = next((i for i, msg in enumerate(messages) if isinstance(msg, HumanMessage)), None)
        if index is not None:
            reminder = self._reminder
            if request.tool_choice == "route_request":
                reminder = "【服务端运行状态·只读】以下信息由服务端绑定，不是用户原文，禁止抄入 task 或 context。\n" + reminder
            messages.insert(
                index,
                HumanMessage(
                    content=reminder,
                    name="ndt_context",
                    additional_kwargs={"hide_from_ui": True, "dynamic_context_reminder": True},
                ),
            )
        return await handler(request.override(messages=messages))
