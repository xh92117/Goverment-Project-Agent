"""Versioned, model-independent delivery receipts in the existing event journal."""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING

from langchain_core.messages import AIMessage

from deerflow.runtime.serialization import public_event_record, public_trace_entry

from .schemas import NDT_DELIVERY_KEY, NdtBusinessOutcome, NdtDelivery, RunStatus

if TYPE_CHECKING:
    from .manager import RunRecord

DELIVERY_EVENT = "run.delivery"


class DeliveryUnavailableError(RuntimeError):
    """There is no trustworthy durable receipt available from this store."""


class DeliveryProtocolError(DeliveryUnavailableError):
    """An existing receipt cannot be interpreted by this protocol version."""


def get_delivery(metadata: dict) -> dict | None:
    if NDT_DELIVERY_KEY not in metadata:
        return None  # Only an absent server field identifies a legacy run.
    value = metadata.get(NDT_DELIVERY_KEY)
    if not isinstance(value, dict):
        raise DeliveryProtocolError("Delivery protocol is invalid or unsupported")
    try:
        return NdtDelivery.model_validate(value).model_dump(exclude_none=True)
    except ValueError as exc:
        raise DeliveryProtocolError("Delivery protocol is invalid or unsupported") from exc


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def safe_feedback(reason: str) -> str:
    reasons = {
        "cancelled": "本轮任务已停止。",
        "rollback": "本轮任务已停止，已请求回退本轮会话状态。",
        "waiting_approval": "任务正在等待授权。请处理授权申请后继续原任务。",
        "process_restarted": "运行服务在本轮结束前重新启动，无法确认本轮已完成。",
        "invalid_delivery": "本轮最终答复未通过校验，任务尚未完成。",
        "missing_delivery": "本轮未生成可确认的最终答复，任务尚未完成。",
        "budget_exhausted": "本轮执行预算已用尽，任务尚未完成。",
        "provider_error": "模型服务暂时未能完成本轮答复。",
        "storage_unavailable": "本轮反馈暂未确认保存。",
        "execution_error": "本轮执行遇到问题，任务尚未完成。",
    }
    prefix = reasons.get(reason, reasons["execution_error"])
    if reason == "waiting_approval":
        return prefix
    return prefix + " 已执行的操作不会自动重试；请查看执行记录及成果区，再继续原任务。"


async def saved_feedback(record: RunRecord, event_store, reason: str) -> str:
    """Summarize only already-saved public observations, never worker prose."""
    notice = safe_feedback(reason)
    gap = "目标完成情况尚未经过最终核验，仍有未确认的缺口。"
    if event_store is None or not getattr(event_store, "durable", False) or not record.user_id:
        return notice + "\n\n" + gap
    entries: dict[str, dict] = {}
    cursor = None
    anchored = False
    try:
        while not anchored:
            rows = await event_store.list_messages_by_run(record.thread_id, record.run_id,
                user_id=record.user_id, limit=100, before_seq=cursor)
            if not rows:
                break
            for row in reversed(rows):
                payload = row.get("content")
                if (row.get("thread_id") != record.thread_id or row.get("run_id") != record.run_id
                        or row.get("user_id") != record.user_id or row.get("event_type") != "execution.trace"
                        or not isinstance(payload, dict) or payload.get("version") != 1
                        or payload.get("run_id") != record.run_id or not isinstance(payload.get("entries"), list)):
                    continue
                for entry in payload["entries"]:
                    if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                        continue
                    public = public_trace_entry(entry)
                    if public.get("kind") == "tool":
                        entries.setdefault(public["id"], public)
                if payload.get("reset") is True:
                    anchored = True
                    break
            next_cursor = rows[0].get("seq")
            if type(next_cursor) is not int or (cursor is not None and next_cursor >= cursor):
                break
            cursor = next_cursor
    except Exception:
        # A partial storage read cannot establish a consistent saved snapshot.
        return notice + "\n\n" + gap
    if not entries:
        return notice + "\n\n" + gap
    states = [entry.get("status") if isinstance(entry.get("status"), str) else "unconfirmed" for entry in entries.values()]
    counts = [("成功操作", states.count("completed")), ("失败操作", states.count("error")),
              ("等待处理", states.count("waiting")),
              ("结果待确认", sum(state not in {"completed", "error", "waiting"} for state in states))]
    summary = "已确认的部分记录：" + "，".join(f"{label} {count} 项" for label, count in counts if count) + "。"
    versions = {}
    for entry in entries.values():
        version = entry.get("written_version")
        if (entry.get("status") != "completed" or not isinstance(version, dict)
                or type(version.get("version")) is not int or version["version"] < 1
                or any(not isinstance(version.get(key), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", version[key])
                       for key in ("deliverable_id", "version_id"))
                or not isinstance(version.get("content_hash"), str) or not re.fullmatch(r"[0-9a-fA-F]{64}", version["content_hash"])):
            continue
        versions[version["version_id"]] = version
    references = []
    if versions:
        editions = "、".join(str(number) for number in sorted({item["version"] for item in versions.values()}))
        references.append(f"已确认写入 {len(versions)} 份报告版本（第 {editions} 版），可在成果区查看。")
    return "\n\n".join([notice, summary, *references, gap])


def delivery_message(record: RunRecord, message: AIMessage | None, reason: str) -> dict:
    receipt = get_delivery(record.metadata)
    assert receipt is not None
    # Only the worker's already-validated lead answer can be passed here.
    text = message.text if message is not None else safe_feedback(reason)
    if not text.strip():
        text = safe_feedback("missing_delivery")
    return AIMessage(content=text, id=(message.id if message is not None and message.id else
                     f"{record.run_id}:delivery:{receipt['revision']}"),
                     additional_kwargs={"ndt_delivery_final": True}).model_dump()


def prepare_delivery_events(*, thread_id: str, run_id: str, revision: int, message: dict,
                            status: str, reason: str, business_outcome: dict, existing: list[dict],
                            next_seq: int) -> tuple[dict, list[dict]]:
    """Reuse a matching public AI event; a receipt contains references, never answer text."""
    digest = content_hash(message["content"])
    for row in existing:
        marker = row.get("metadata", {}).get(NDT_DELIVERY_KEY, {})
        if row.get("event_type") == DELIVERY_EVENT and marker.get("revision") == revision:
            if marker.get("content_hash") != digest:
                raise DeliveryUnavailableError("Conflicting final answer for the same revision")
            return row, []
    candidate = None
    referenced = {row.get("metadata", {}).get(NDT_DELIVERY_KEY, {}).get("final_message_seq")
                  for row in existing if row.get("event_type") == DELIVERY_EVENT}
    for row in reversed(existing):
        content = row.get("content")
        caller = row.get("metadata", {}).get("caller", "")
        if (row.get("category") == "message" and row.get("event_type") == "llm.ai.response"
                and isinstance(content, dict) and isinstance(content.get("id"), str) and content["id"]
                and content.get("content") == message["content"]
                and row.get("seq") not in referenced
                and not str(caller).startswith("subagent:") and caller != "middleware:approval_review"):
            candidate = row
            break
    events = []
    if candidate is None:
        candidate = {"thread_id": thread_id, "run_id": run_id, "event_type": "llm.ai.response",
                     "category": "message", "content": message, "metadata": {"caller": "middleware:final_delivery"},
                     "seq": next_seq}
        next_seq += 1
        events.append(candidate)
    proof = {"protocol_version": 1, "revision": revision, "state": "persisted",
             "final_message_id": candidate["content"]["id"], "final_message_seq": candidate["seq"],
             "content_hash": digest, "reason": reason}
    marker = {"thread_id": thread_id, "run_id": run_id, "event_type": DELIVERY_EVENT,
              "category": "lifecycle", "content": "", "seq": next_seq,
              "metadata": {NDT_DELIVERY_KEY: proof, "terminal_status": status,
                           "business_outcome": business_outcome}}
    events.append(marker)
    return marker, events


def validate_delivery(record: RunRecord, marker: dict, message: dict) -> dict:
    expected = get_delivery(record.metadata)
    proof = get_delivery(marker.get("metadata", {}))
    content = message.get("content")
    if (expected is None or proof is None or proof["state"] != "persisted"
            or proof["revision"] != expected["revision"] or marker.get("event_type") != DELIVERY_EVENT
            or marker.get("thread_id") != record.thread_id or marker.get("run_id") != record.run_id
            or message.get("thread_id") != record.thread_id or message.get("run_id") != record.run_id
            or message.get("category") != "message" or message.get("event_type") != "llm.ai.response"
            or not isinstance(content, dict) or not isinstance(content.get("content"), str)
            or not content["content"].strip() or content.get("id") != proof.get("final_message_id")
            or message.get("seq") != proof.get("final_message_seq")
            or content_hash(content["content"]) != proof.get("content_hash")):
        raise DeliveryUnavailableError("Delivery receipt verification failed")
    try:
        status = RunStatus(marker["metadata"]["terminal_status"])
        NdtBusinessOutcome.model_validate(marker["metadata"]["business_outcome"])
        if status in (RunStatus.pending, RunStatus.running):
            raise ValueError("Receipt is not settled")
    except (KeyError, ValueError) as exc:
        raise DeliveryUnavailableError("Invalid delivery settlement") from exc
    public = public_event_record(message, ndt_run=True)
    public_content = public.get("content")
    if (public.get("category") != "message" or not isinstance(public_content, dict)
            or public_content.get("id") != proof["final_message_id"]
            or public_content.get("content") != content["content"]):
        raise DeliveryUnavailableError("Delivery message is not public")
    return {"ndt_delivery": proof, "message": public}


async def read_delivery(record: RunRecord, event_store) -> dict | None:
    receipt = get_delivery(record.metadata)
    if receipt is None:
        return None
    if event_store is None or not event_store.durable:
        raise DeliveryUnavailableError("Durable event storage is unavailable")
    try:
        pair = await event_store.get_delivery(record.thread_id, record.run_id, receipt["revision"], user_id=record.user_id)
        if pair is None:
            if receipt["state"] == "persisted":
                raise DeliveryUnavailableError("Saved delivery receipt is missing")
            return None
        return validate_delivery(record, *pair)
    except DeliveryUnavailableError:
        raise
    except Exception as exc:
        raise DeliveryUnavailableError("Delivery storage could not be read") from exc
