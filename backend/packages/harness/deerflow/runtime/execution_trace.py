"""Display-only execution events. Never feed these records back to a model.

Callbacks may run on expert threads. Mutations are bounded and coalesced under a
lock; only the owning run loop publishes SSE and writes durable settlements.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import ToolMessage

from deerflow.tools.ndt_protocol import EXPERT_TOOLS
from deerflow.runtime.serialization import public_trace_entry
from deerflow.tools.results import tool_result_status

logger = logging.getLogger(__name__)
TRACE_TYPE = "execution_trace"
MAX_ENTRIES = 256
MAX_TEXT = 24000


def message_parts(message) -> tuple[str, str]:
    content = getattr(message, "content", "")
    extra = getattr(message, "additional_kwargs", {}) or {}
    reasoning = extra.get("reasoning_content", extra.get("reasoning", ""))
    reasoning = reasoning if isinstance(reasoning, str) else ""
    if isinstance(content, str):
        return content, reasoning
    text, thoughts = [], []
    for block in content or []:
        if isinstance(block, str):
            text.append(block)
        elif isinstance(block, dict):
            if block.get("type") == "text":
                text.append(block.get("text", ""))
            elif block.get("type") in {"thinking", "reasoning"}:
                thoughts.append(block.get("thinking", block.get("reasoning", block.get("text", ""))))
    return "".join(x for x in text if isinstance(x, str)), reasoning or "".join(x for x in thoughts if isinstance(x, str))


def input_summary(value: Any) -> str:
    """Allowlisted targets only: no arbitrary tool payloads or credentials."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return ""
    if not isinstance(value, dict):
        return ""
    value = value.get("action", value)
    if not isinstance(value, dict):
        return ""
    return " · ".join(str(value[key])[:300] for key in ("query", "url", "path", "file_path", "role")
                      if isinstance(value.get(key), str))[:600]


class ExecutionTrace:
    def __init__(self, bridge, event_store, thread_id: str, run_id: str):
        self.bridge, self.event_store = bridge, event_store
        self.thread_id, self.run_id = thread_id, run_id
        self.loop = asyncio.get_running_loop()
        self.lock = threading.Lock()
        self.entries: dict[str, dict] = {}
        self.dirty: set[str] = set()
        self.durable: set[str] = set()
        self.revision = 0
        self.truncated = False
        self.closed = False
        self.wakeup = asyncio.Event()
        self.pump = self.loop.create_task(self._pump())

    def update(self, identity: str, *, append: dict | None = None, persist=False, **fields):
        with self.lock:
            if self.closed:
                return
            if identity not in self.entries:
                if len(self.entries) >= MAX_ENTRIES and fields.get("kind") != "answer":
                    self.truncated = True
                    return
                self.entries[identity] = {"id": identity, "order": len(self.entries), "started_at": time.time() * 1000}
            entry = self.entries[identity]
            if fields.get("status") in {"queued", "running", "preparing"}:
                entry.pop("ended_at", None)
                entry.pop("written_version", None)
                entry.pop("wait_reason", None)
            if fields.get("ended_at", 0) is None:
                fields.pop("ended_at")
                entry.pop("ended_at", None)
            entry.update(fields)
            limit = None if entry.get("kind") == "answer" else MAX_TEXT
            for key, value in (append or {}).items():
                combined = entry.get(key, "") + value
                entry[key] = combined[:limit]
                if limit is not None and len(combined) > limit:
                    entry["truncated"] = True
            for key in ("text", "reasoning"):
                if limit is not None and len(entry.get(key, "")) > limit:
                    entry[key] = entry[key][:MAX_TEXT]
                    entry["truncated"] = True
            self.dirty.add(identity)
            if persist:
                self.durable.add(identity)
        self.loop.call_soon_threadsafe(self.wakeup.set)

    def callback(self, actor="lead", label="主智能体", parent_id=None, guard=None):
        return ExecutionCallback(self, actor, label, parent_id, guard)

    async def restore(self):
        if self.event_store is None:
            return
        rows = await self.event_store.list_messages_by_run(self.thread_id, self.run_id, limit=200)
        for row in rows:
            payload = row.get("content")
            if row.get("event_type") != "execution.trace" or not isinstance(payload, dict):
                continue
            if payload.get("reset"):
                self.entries.clear()
            self.entries.update({entry["id"]: public_trace_entry(entry) for entry in payload.get("entries", [])})
            self.revision = max(self.revision, payload.get("revision", 0))
        self.dirty.update(self.entries)
        self.wakeup.set()

    def observe_main(self, mode, chunk, guard=None):
        # Only called AFTER the worker's research guard. No provisional delivery
        # or hidden reviewer output may enter the user-facing answer snapshot.
        if mode == "messages" and isinstance(chunk, (tuple, list)) and chunk:
            message = chunk[0]
            if getattr(message, "type", "") not in {"ai", "AIMessageChunk"} or not getattr(message, "id", None):
                return
            text, _ = message_parts(message)
            if text:
                self.update("answer:" + message.id, kind="answer", actor_id="lead", actor_label="主智能体",
                            title="回答", status="running", append={"text": text})
        elif mode == "updates" and isinstance(chunk, dict):
            for update in chunk.values():
                if not isinstance(update, dict):
                    continue
                for message in update.get("messages", []):
                    if getattr(message, "type", "") != "ai" or not getattr(message, "id", None):
                        continue
                    if (guard and message.id in guard.get("message_ids", set())
                            and not (getattr(message, "additional_kwargs", {}) or {}).get("research_delivery_gated")):
                        continue
                    if (getattr(message, "additional_kwargs", {}) or {}).get("approval_stopped"):
                        with self.lock:
                            waiting = [key for key, entry in self.entries.items() if entry.get("status") == "waiting"
                                       and entry.get("wait_reason") != "parameters" and entry.get("title") != "ndt:wait_parameters"]
                        for key in waiting:
                            self.update(key, status="cancelled", ended_at=time.time() * 1000, persist=True)
                    text, _ = message_parts(message)
                    # Complete message replaces deltas; it never appends them twice.
                    if text:
                        self.update("answer:" + message.id, kind="answer", actor_id="lead", actor_label="主智能体",
                                    title="回答", status="completed", text=text, persist=True)

    async def _publish(self, final=False):
        with self.lock:
            if not self.dirty and not final:
                return
            self.revision += 1
            identities = list(self.entries) if final else sorted(self.dirty, key=lambda key: self.entries[key]["order"])
            payload = {"type": TRACE_TYPE, "version": 1, "run_id": self.run_id, "revision": self.revision,
                       "reset": final, "truncated": self.truncated,
                       "entries": [public_trace_entry(self.entries[key]) for key in identities]}
            saved = payload if final else {**payload, "entries": [entry for entry in payload["entries"] if entry["id"] in self.durable]}
            self.dirty.clear()
            self.durable.clear()
        if self.event_store is not None and saved["entries"]:
            await self.event_store.put(thread_id=self.thread_id, run_id=self.run_id,
                                       event_type="execution.trace", category="message", content=saved)
        await self.bridge.publish(self.run_id, "custom", payload)

    async def _pump(self):
        while True:
            await self.wakeup.wait()
            self.wakeup.clear()
            await asyncio.sleep(0.08)
            try:
                await self._publish()
            except Exception:
                logger.exception("Execution trace publication failed for %s", self.run_id)

    async def finish(self, status: str):
        with self.lock:
            self.closed = True
            for entry in self.entries.values():
                if entry.get("status") == "waiting" and (entry.get("wait_reason") == "parameters" or entry.get("title") == "ndt:wait_parameters"):
                    continue
                if entry.get("status") in {"queued", "running", "preparing", "waiting"}:
                    entry.update(status="completed" if entry.get("kind") == "answer" and status == "success" else
                                 "waiting" if status == "waiting_approval" else "unconfirmed",
                                 ended_at=time.time() * 1000)
        self.pump.cancel()
        try:
            await self.pump
        except asyncio.CancelledError:
            pass
        await self._publish(final=True)


class ExecutionCallback(BaseCallbackHandler):
    run_inline = True

    def __init__(self, trace, actor, label, parent_id, guard):
        self.trace, self.actor, self.label, self.parent_id, self.guard = trace, actor, label, parent_id, guard
        self.models: set[str] = set()
        self.tools: dict[str, str] = {}
        self.resume_requests: dict[str, str] = {}

    def _fields(self):
        return {"actor_id": self.actor, "actor_label": self.label, "parent_id": self.parent_id}

    def on_chat_model_start(self, serialized, messages, *, run_id, tags=None, metadata=None, **kwargs):
        if any(str(tag).startswith("middleware:") for tag in tags or []):
            return
        if (metadata or {}).get("langgraph_node") not in (None, "model"):
            return
        if self.guard and self.guard.get("suppress"):
            return
        rid = str(run_id)
        self.models.add(rid)
        self.trace.update("model:" + rid, kind="model", title="生成回复", status="running", attempt_id=rid,
                          persist=True, **self._fields())

    def on_llm_new_token(self, token, *, run_id, chunk=None, **kwargs):
        if str(run_id) not in self.models or (self.guard and self.guard.get("suppress")):
            return
        message = getattr(chunk, "message", None)
        if getattr(message, "tool_call_chunks", None):
            self.trace.update("model:" + str(run_id), title="准备工具调用", status="preparing")

    def on_llm_end(self, response, *, run_id, **kwargs):
        rid = str(run_id)
        if rid not in self.models:
            return
        self.models.discard(rid)
        self.trace.update("model:" + rid, status="completed", ended_at=time.time() * 1000, persist=True)

    def on_llm_error(self, error, *, run_id, **kwargs):
        if str(run_id) in self.models:
            self.models.discard(str(run_id))
            self.trace.update("model:" + str(run_id), status="error", detail="模型调用失败", ended_at=time.time() * 1000, persist=True)

    def on_tool_start(self, serialized, input_str, *, run_id, parent_run_id=None, inputs=None, **kwargs):
        # Wrapped integrations invoke their underlying tool with the same callbacks.
        # Only the outer invocation owns the user-visible result and status.
        if str(parent_run_id) in self.tools:
            return
        rid = str(run_id)
        name = (serialized or {}).get("name", "工具")
        args = inputs or {}
        if name == "ndt_action" and isinstance(args.get("action"), dict):
            args = args["action"]
            if isinstance(args.get("operation"), str):
                name = "ndt:" + args["operation"]
        elif name in EXPERT_TOOLS:
            name = "ndt:" + EXPERT_TOOLS[name]
        if name == "ndt:resume" and isinstance(args.get("action_id"), str):
            self.resume_requests[rid] = args["action_id"]
        call_id = kwargs.get("tool_call_id")
        identity = f"tool:{self.actor}:{call_id}" if call_id else "tool:" + rid
        self.tools[rid] = identity
        self.trace.update(identity, kind="tool", title=name, status="running",
                          **({"detail": input_summary(inputs or input_str)} if self.actor == "lead" else {}),
                          persist=True, **({"tool_call_id": call_id} if call_id else {}), **self._fields())

    def on_tool_end(self, output, *, run_id, **kwargs):
        rid = str(run_id)
        if rid not in self.tools:
            return
        status = "unconfirmed"
        fields = {}
        if isinstance(output, ToolMessage):
            status = tool_result_status(output.content, status=output.status, extra_error=output.additional_kwargs.get("error"))
            try:
                payload = json.loads(output.content) if isinstance(output.content, str) else {}
            except ValueError:
                payload = {}
            if status == "waiting" and isinstance(payload, dict) and payload.get("state") in {"waiting_parameters", "waiting_approval"}:
                fields["wait_reason"] = "parameters" if payload["state"] == "waiting_parameters" else "approval"
                if fields["wait_reason"] == "parameters" and isinstance(payload.get("action_id"), str):
                    fields["waiting_action_id"] = payload["action_id"]
            title = self.trace.entries.get(self.tools[rid], {}).get("title")
            if (status == "completed" and title in {"ndt:draft_create", "ndt:draft_update"}
                    and isinstance(payload, dict) and payload.get("state") == "succeeded"):
                data = payload.get("data")
                if (isinstance(data, dict) and data.get("kind") == "report" and type(data.get("version")) is int
                        and data["version"] > 0 and all(isinstance(data.get(k), str) and data[k] for k in ("deliverable_id", "version_id", "content_hash"))):
                    fields["written_version"] = {key: data[key] for key in ("deliverable_id", "version_id", "version", "content_hash")}
            wait_id = self.resume_requests.pop(rid, None)
            if wait_id and status == "completed" and isinstance(payload, dict) and payload.get("state") == "succeeded":
                with self.trace.lock:
                    resumed = [key for key, entry in self.trace.entries.items()
                               if entry.get("status") == "waiting" and entry.get("waiting_action_id") == wait_id]
                for key in resumed:
                    self.trace.update(key, status="completed", ended_at=time.time() * 1000, persist=True)
        self.trace.update(self.tools[rid], status=status, ended_at=time.time() * 1000, persist=True, **fields,
                          **({"tool_call_id": output.tool_call_id} if isinstance(output, ToolMessage) else {}))

    def on_tool_error(self, error, *, run_id, **kwargs):
        if str(run_id) in self.tools:
            self.trace.update(self.tools[str(run_id)], status="error", detail="工具执行失败", ended_at=time.time() * 1000, persist=True)
