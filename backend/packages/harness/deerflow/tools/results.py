"""One result classifier for execution receipts, approvals and tool wrappers."""

import json

from langchain_core.messages import ToolMessage

SUCCESS_STATUSES = {"completed", "done", "ok", "success", "succeeded", "recorded"}
FAILURE_STATUSES = {"error", "failed", "rejected", "blocked", "denied", "cancelled", "interrupted", "timeout", "timed_out"}


def tool_result_status(content, *, status=None, extra_error=False) -> str:
    """Classify a received tool result for live events and durable history, before projection."""
    if status == "error" or extra_error:
        return "error"
    non_text_payload = False
    if isinstance(content, list):
        non_text_payload = any(
            isinstance(block, dict) and block.get("type") in {"image", "image_url", "audio", "file", "resource"} and any(block.get(key) for key in ("image_url", "data", "base64", "resource", "url", "source")) for block in content
        )
        content = "\n".join(block if isinstance(block, str) else str(block.get("text", "")) for block in content if isinstance(block, (str, dict)))
    if isinstance(content, str):
        if not content.strip():
            return "completed" if non_text_payload else "unconfirmed"
        if content.lstrip().lower().startswith(("error:", "fetch blocked:", "fetch request failed:", "invalid url:", "toolexception:")):
            return "error"
        try:
            payload = json.loads(content)
        except ValueError:
            return "completed"
    else:
        payload = content
    if payload in (None, [], ""):
        return "unconfirmed"
    if isinstance(payload, dict):
        if payload.get("isError") is True or payload.get("is_error") is True or payload.get("success") is False or payload.get("ok") is False or payload.get("error"):
            return "error"
        statuses = [str(payload[key]).lower() for key in ("status", "state") if key in payload]
        if any(status in FAILURE_STATUSES for status in statuses):
            return "error"
        if any(state in {"waiting_parameters", "waiting_approval"} for state in statuses):
            return "waiting"
        if payload.get("results") == [] and all(state in SUCCESS_STATUSES or state == "empty" for state in statuses):
            return "no_results"
        if any(state not in SUCCESS_STATUSES for state in statuses) or ("results" in payload and not payload["results"]):
            return "unconfirmed"
    return "completed"


def tool_result_outcome(message: ToolMessage) -> str:
    status = tool_result_status(message.content, status=message.status, extra_error=message.additional_kwargs.get("error"))
    # Business evidence and write authorization still require a positive result.
    return {"completed": "succeeded", "error": "failed"}.get(status, "empty")


def tool_result_succeeded(message: ToolMessage) -> bool:
    return tool_result_outcome(message) == "succeeded"


def normalize_tool_result(message: ToolMessage) -> ToolMessage:
    if message.status != "error" and tool_result_outcome(message) == "failed":
        return message.model_copy(update={"status": "error"})
    return message
