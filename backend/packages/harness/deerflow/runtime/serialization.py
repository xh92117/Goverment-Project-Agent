"""Canonical serialization for LangChain / LangGraph objects.

Provides a single source of truth for converting LangChain message
objects, Pydantic models, and LangGraph state dicts into plain
JSON-serialisable Python structures.

Consumers: ``deerflow.runtime.runs.worker`` (SSE publishing) and
``app.gateway.routers.threads`` (REST responses).
"""

from __future__ import annotations

import json
from typing import Any

from deerflow.tools.ndt_protocol import NATIVE_MESSAGES
from deerflow.tools.results import tool_result_status


def public_trace_entry(entry: dict) -> dict:
    """Only the lead's answer carries business text on the public timeline."""
    fields = {"id", "order", "kind", "actor_id", "actor_label", "parent_id", "tool_call_id",
              "title", "status", "started_at", "ended_at", "attempt_id"}
    if entry.get("actor_id") == "lead":
        if entry.get("kind") == "answer":
            fields.update(("text", "truncated"))
        elif entry.get("kind") == "tool":
            fields.add("detail")
    result = {key: value for key, value in entry.items() if key in fields}
    if entry.get("wait_reason") in {"parameters", "approval"}:
        result["wait_reason"] = entry["wait_reason"]
        if entry.get("wait_reason") == "parameters" and isinstance(entry.get("waiting_action_id"), str):
            result["waiting_action_id"] = entry["waiting_action_id"]
    version = entry.get("written_version")
    if entry.get("kind") == "tool" and entry.get("title") in {"ndt:draft_create", "ndt:draft_update"} and isinstance(version, dict):
        result["written_version"] = {k: version[k] for k in ("deliverable_id", "version_id", "version", "content_hash") if k in version}
    return result


# These are durable server projections. A rejected proposal or in-progress
# review may contain private excerpts, even when the tool message is redacted.
_PRIVATE_NDT_STATE = frozenset({
    "ndt_review_retry", "ndt_lookup_followup", "ndt_feedback", "ndt_progress", "ndt_intake_calls", "ndt_dispatches",
    "ndt_goals", "ndt_pending_reviews", "ndt_report_rows", "ndt_report_meta", "ndt_branch_outcomes", "ndt_continue", "ndt_retry_counts",
    "ndt_turn_id", "ndt_contract_id", "ndt_stage",
})


def serialize_lc_object(obj: Any) -> Any:
    """Recursively serialize a LangChain object to a JSON-serialisable dict."""
    if obj is None:
        return None
    if isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        if obj.get("type") == "execution_trace" and isinstance(obj.get("entries"), list):
            return {**obj, "entries": [public_trace_entry(entry) for entry in obj["entries"] if isinstance(entry, dict)]}
        if "tool_call_id" in obj and (obj.get("type") == "tool" or obj.get("role") == "tool"):
            extra = obj.get("additional_kwargs")
            obj = {**obj, "result_status": tool_result_status(obj.get("content"), status=obj.get("status"),
                                                              extra_error=isinstance(extra, dict) and extra.get("error"))}
        if obj.get("name") in NATIVE_MESSAGES | {"read_knowledge_handoff"} and "tool_call_id" in obj:
            # A model/checkpoint retains the complete worker handoff. The chat,
            # event history and status clients only consume its execution state.
            payload = obj.get("content")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    payload = {}
            state = {key: payload[key] for key in ("state", "error_code", "action_id") if isinstance(payload, dict) and key in payload}
            return {**{key: obj[key] for key in ("id", "name", "type", "tool_call_id", "status", "result_status") if key in obj},
                    "content": json.dumps(state, ensure_ascii=False)}
        return {k: serialize_lc_object(v) for k, v in obj.items() if k not in _PRIVATE_NDT_STATE}
    if isinstance(obj, (list, tuple)):
        return [serialize_lc_object(item) for item in obj]
    # Pydantic v2
    if hasattr(obj, "model_dump"):
        try:
            return serialize_lc_object(obj.model_dump())
        except Exception:
            pass
    # Pydantic v1 / older objects
    if hasattr(obj, "dict"):
        try:
            return serialize_lc_object(obj.dict())
        except Exception:
            pass
    # Last resort
    try:
        return str(obj)
    except Exception:
        return repr(obj)


def serialize_channel_values(channel_values: dict[str, Any]) -> dict[str, Any]:
    """Serialize channel values, stripping internal LangGraph keys.

    Internal keys like ``__pregel_*`` and ``__interrupt__`` are removed
    to match what the LangGraph Platform API returns.
    """
    result: dict[str, Any] = {}
    for key, value in channel_values.items():
        if key.startswith("__pregel_") or key == "__interrupt__" or key in _PRIVATE_NDT_STATE:
            continue
        result[key] = serialize_lc_object(value)
    return result


def serialize_messages_tuple(obj: Any) -> Any:
    """Serialize a messages-mode tuple ``(chunk, metadata)``."""
    if isinstance(obj, tuple) and len(obj) == 2:
        chunk, metadata = obj
        return [serialize_lc_object(chunk), metadata if isinstance(metadata, dict) else {}]
    return serialize_lc_object(obj)


def public_event_record(row: dict, *, ndt_run: bool | None = None) -> dict:
    """Project stored records at the API boundary, including pre-policy history."""
    caller = (row.get("metadata") or {}).get("caller", "")
    if ndt_run is False:
        return row
    if isinstance(caller, str) and (caller.startswith("subagent:ndt-") or (ndt_run and caller.startswith("subagent:"))
                                   or caller == "middleware:approval_review"):
        metadata = {key: value for key, value in row["metadata"].items()
                    if key in {"caller", "status", "usage", "latency_ms", "llm_call_index", "model_name"}}
        return {**row, "metadata": metadata, "content": {}, "category": "trace"}
    return {**row, "content": serialize_lc_object(row["content"])} if "content" in row else row


def serialize(obj: Any, *, mode: str = "") -> Any:
    """Serialize LangChain objects with mode-specific handling.

    * ``messages`` — obj is ``(message_chunk, metadata_dict)``
    * ``values`` — obj is the full state dict; ``__pregel_*`` keys stripped
    * everything else — recursive ``model_dump()`` / ``dict()`` fallback
    """
    if mode == "messages":
        return serialize_messages_tuple(obj)
    if mode == "values":
        return serialize_channel_values(obj) if isinstance(obj, dict) else serialize_lc_object(obj)
    return serialize_lc_object(obj)
