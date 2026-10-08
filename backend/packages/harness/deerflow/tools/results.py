"""One result classifier for execution receipts, approvals and tool wrappers."""

import json

from langchain_core.messages import ToolMessage

SUCCESS_STATUSES = {"completed", "done", "ok", "success", "succeeded", "recorded"}
FAILURE_STATUSES = {"error", "failed", "rejected", "blocked", "denied", "cancelled", "interrupted", "timeout", "timed_out"}


def tool_result_outcome(message: ToolMessage) -> str:
    if message.status == "error":
        return "failed"
    content = message.content
    non_text_payload = False
    if isinstance(content, list):
        non_text_payload = any(
            isinstance(block, dict) and block.get("type") in {"image", "image_url", "audio", "file", "resource"} and any(block.get(key) for key in ("image_url", "data", "base64", "resource", "url", "source")) for block in content
        )
        content = "\n".join(block if isinstance(block, str) else str(block.get("text", "")) for block in content if isinstance(block, (str, dict)))
    if not isinstance(content, str) or not content.strip():
        return "succeeded" if non_text_payload else "empty"
    if content.lstrip().startswith(("Error:", "Fetch blocked:", "Fetch request failed:", "Invalid URL:")):
        return "failed"
    try:
        payload = json.loads(content)
    except (TypeError, ValueError):
        return "succeeded"
    if payload in (None, [], ""):
        return "empty"
    if isinstance(payload, dict):
        if payload.get("isError") is True or payload.get("is_error") is True or payload.get("success") is False or payload.get("ok") is False or payload.get("error"):
            return "failed"
        statuses = [str(payload[key]).lower() for key in ("status", "state") if key in payload]
        if any(status in FAILURE_STATUSES for status in statuses):
            return "failed"
        if any(status not in SUCCESS_STATUSES for status in statuses) or ("results" in payload and not payload["results"]):
            return "empty"
    return "succeeded"


def tool_result_succeeded(message: ToolMessage) -> bool:
    return tool_result_outcome(message) == "succeeded"


def normalize_tool_result(message: ToolMessage) -> ToolMessage:
    if message.status != "error" and tool_result_outcome(message) == "failed":
        return message.model_copy(update={"status": "error"})
    return message
