"""Runs endpoints — create, stream, wait, cancel.

Implements the LangGraph Platform runs API on top of
:class:`deerflow.agents.runs.RunManager` and
:class:`deerflow.agents.stream_bridge.StreamBridge`.

SSE format is aligned with the LangGraph Platform protocol so that
the ``useStream`` React hook from ``@langchain/langgraph-sdk/react``
works without modification.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from app.gateway.authz import require_permission
from app.gateway.deps import (
    get_checkpointer,
    get_current_user,
    get_run_event_store,
    get_run_manager,
    get_run_store,
    get_stream_bridge,
)
from app.gateway.pagination import trim_run_message_page
from app.gateway.services import clean_task_policy_controls, sse_consumer, start_run, wait_for_run_completion
from deerflow.runtime import RunRecord, RunStatus, serialize_channel_values
from deerflow.runtime.runs.delivery import DeliveryProtocolError, DeliveryUnavailableError, get_delivery, read_delivery
from deerflow.runtime.runs.schemas import NDT_BUSINESS_OUTCOME_KEY, NdtBusinessOutcome, NdtDelivery
from deerflow.runtime.serialization import public_event_record

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/threads", tags=["runs"])


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class RunCreateRequest(BaseModel):
    assistant_id: str | None = Field(default=None, description="Agent / assistant to use")
    input: dict[str, Any] | None = Field(default=None, description="Graph input (e.g. {messages: [...]})")
    command: dict[str, Any] | None = Field(default=None, description="LangGraph Command")
    metadata: dict[str, Any] | None = Field(default=None, description="Run metadata")
    config: dict[str, Any] | None = Field(default=None, description="RunnableConfig overrides")
    context: dict[str, Any] | None = Field(default=None, description="Agent Base context overrides (model_name, thinking_enabled, etc.)")
    webhook: str | None = Field(default=None, description="Completion callback URL")
    checkpoint_id: str | None = Field(default=None, description="Resume from checkpoint")
    checkpoint: dict[str, Any] | None = Field(default=None, description="Full checkpoint object")
    interrupt_before: list[str] | Literal["*"] | None = Field(default=None, description="Nodes to interrupt before")
    interrupt_after: list[str] | Literal["*"] | None = Field(default=None, description="Nodes to interrupt after")
    stream_mode: list[str] | str | None = Field(default=None, description="Stream mode(s)")
    stream_subgraphs: bool = Field(default=False, description="Include subgraph events")
    stream_resumable: bool | None = Field(default=None, description="SSE resumable mode")
    on_disconnect: Literal["cancel", "continue"] = Field(default="cancel", description="Behaviour on SSE disconnect")
    on_completion: Literal["delete", "keep"] = Field(default="keep", description="Delete temp thread on completion")
    multitask_strategy: Literal["reject", "rollback", "interrupt", "enqueue"] = Field(default="reject", description="Concurrency strategy")
    after_seconds: float | None = Field(default=None, description="Delayed execution")
    if_not_exists: Literal["reject", "create"] = Field(default="create", description="Thread creation policy")
    feedback_keys: list[str] | None = Field(default=None, description="LangSmith feedback keys")


class RunResponse(BaseModel):
    run_id: str
    thread_id: str
    assistant_id: str | None = None
    status: str
    error: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    kwargs: dict[str, Any] = Field(default_factory=dict)
    multitask_strategy: str = "reject"
    created_at: str = ""
    updated_at: str = ""
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_tokens: int = 0
    llm_call_count: int = 0
    lead_agent_tokens: int = 0
    subagent_tokens: int = 0
    middleware_tokens: int = 0
    message_count: int = 0
    pending_approval: bool = False
    can_resume_delivery: bool = False
    ndt_business_outcome: NdtBusinessOutcome | None = None
    ndt_delivery: NdtDelivery | None = None


class ThreadTokenUsageModelBreakdown(BaseModel):
    tokens: int = 0
    runs: int = 0


class ThreadTokenUsageCallerBreakdown(BaseModel):
    lead_agent: int = 0
    subagent: int = 0
    middleware: int = 0


class ThreadTokenUsageResponse(BaseModel):
    thread_id: str
    total_tokens: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_runs: int = 0
    by_model: dict[str, ThreadTokenUsageModelBreakdown] = Field(default_factory=dict)
    by_caller: ThreadTokenUsageCallerBreakdown = Field(default_factory=ThreadTokenUsageCallerBreakdown)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _cancel_conflict_detail(run_id: str, record: RunRecord) -> str:
    if record.status in (RunStatus.pending, RunStatus.running):
        return f"Run {run_id} is not active on this worker and cannot be cancelled"
    return f"Run {run_id} is not cancellable (status: {record.status.value})"


def _delivery_receipt(record: RunRecord) -> dict | None:
    try:
        return get_delivery(record.metadata) if record.assistant_id == "ndt" else None
    except DeliveryProtocolError as exc:
        raise HTTPException(503, "交付协议暂不支持，交付状态未知，请稍后重试。") from exc


def _record_to_response(record: RunRecord, *, can_resume_delivery: bool = False) -> RunResponse:
    metadata = clean_task_policy_controls(record.metadata)
    summary = record.metadata.get("ndt_task_policy")
    if (record.assistant_id == "ndt" and isinstance(summary, dict) and set(summary) == {"version", "revision"}
            and all(type(summary[key]) is int and summary[key] > 0 for key in summary)):
        metadata["ndt_task_policy"] = dict(summary)
    contract = record.metadata.get("ndt_task_contract")
    if (record.assistant_id == "ndt" and contract == {"version": 1} and type(contract["version"]) is int):
        metadata["ndt_task_contract"] = {"version": 1}
    outcome = None
    delivery = _delivery_receipt(record)
    if record.assistant_id == "ndt" and (record.status in (RunStatus.success, RunStatus.waiting_approval)
                                       or (delivery and delivery["state"] == "persisted")):
        if stored := record.metadata.get(NDT_BUSINESS_OUTCOME_KEY):
            try:
                candidate = NdtBusinessOutcome.model_validate(stored)
                if (candidate.status == "waiting_approval") == (record.status == RunStatus.waiting_approval):
                    outcome = candidate
            except ValidationError:
                pass
        if outcome is None and record.status == RunStatus.waiting_approval:
            outcome = NdtBusinessOutcome(status="waiting_approval", goals=[])
    return RunResponse(
        run_id=record.run_id,
        thread_id=record.thread_id,
        assistant_id=record.assistant_id,
        status=record.status.value,
        error="运行失败，请检查模型配置后重试；联系管理员时提供运行 ID。" if record.status == RunStatus.error else None,
        metadata=metadata,
        kwargs=clean_task_policy_controls(record.kwargs),
        multitask_strategy=record.multitask_strategy,
        created_at=record.created_at,
        updated_at=record.updated_at,
        total_input_tokens=record.total_input_tokens,
        total_output_tokens=record.total_output_tokens,
        total_tokens=record.total_tokens,
        llm_call_count=record.llm_call_count,
        lead_agent_tokens=record.lead_agent_tokens,
        subagent_tokens=record.subagent_tokens,
        middleware_tokens=record.middleware_tokens,
        message_count=record.message_count,
        pending_approval=record.status == RunStatus.waiting_approval,
        can_resume_delivery=can_resume_delivery,
        ndt_business_outcome=outcome,
        ndt_delivery=delivery,
    )


async def _reconcile_run_delivery(record: RunRecord, request: Request) -> RunRecord:
    delivery = _delivery_receipt(record)
    if delivery is None or (delivery["state"] == "persisted"
                            and record.status not in {RunStatus.pending, RunStatus.running}):
        return record
    try:
        return await get_run_manager(request).reconcile_delivery(record, get_run_event_store(request))
    except DeliveryProtocolError as exc:
        raise HTTPException(503, "交付协议暂不支持，交付状态未知，请稍后重试。") from exc


async def _owned_run(run_id: str, owner: str | None, request: Request) -> RunRecord | None:
    try:
        return await get_run_manager(request).get(run_id, user_id=owner, raise_on_store_error=True)
    except DeliveryUnavailableError as exc:
        raise HTTPException(503, "运行记录暂不可读取，交付状态未知，请稍后重试。") from exc


async def _owned_runs(thread_id: str, owner: str | None, request: Request) -> list[RunRecord]:
    try:
        return await get_run_manager(request).list_by_thread(thread_id, user_id=owner, raise_on_store_error=True)
    except DeliveryUnavailableError as exc:
        raise HTTPException(503, "运行记录暂不可读取，交付状态未知，请稍后重试。") from exc


async def run_delivery_response(record: RunRecord, request: Request) -> dict:
    """Read only this owned run's server-issued final receipt and public message."""
    if _delivery_receipt(record) is None:
        return {"run_id": record.run_id, "ndt_delivery": None, "message": None}
    record = await _reconcile_run_delivery(record, request)
    receipt = _delivery_receipt(record)
    try:
        saved = await read_delivery(record, get_run_event_store(request))
    except DeliveryProtocolError as exc:
        raise HTTPException(503, "交付协议暂不支持，交付状态未知，请稍后重试。") from exc
    except DeliveryUnavailableError:
        receipt = {"protocol_version": receipt["protocol_version"], "revision": receipt["revision"],
                   "state": "unknown", "reason": "storage_unavailable"}
        saved = None
    return {"run_id": record.run_id, **(saved or {"ndt_delivery": receipt, "message": None})}


async def ndt_wait_response(record: RunRecord, request: Request) -> dict | None:
    if _delivery_receipt(record) is None:
        return None
    delivery = await run_delivery_response(record, request)
    message = delivery["message"]
    outcome = _record_to_response(record).ndt_business_outcome
    return {"status": record.status.value, "ndt_delivery": delivery["ndt_delivery"],
            "ndt_business_outcome": outcome.model_dump() if outcome is not None else None,
            "messages": [message["content"]] if message is not None else []}


async def _recoverable_delivery_run(records: list[RunRecord], request: Request) -> str | None:
    from app.gateway.approval_service import can_resume_delivery

    if records:
        latest = records[0]
        if latest.assistant_id == "ndt" and latest.status == RunStatus.error and not any(
            other.created_at >= latest.created_at or other.status in {RunStatus.pending, RunStatus.running, RunStatus.waiting_approval}
            or (other.task is not None and not other.task.done()) for other in records[1:]
        ) and await can_resume_delivery(latest, request):
            return latest.run_id
    return None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/{thread_id}/runs", response_model=RunResponse)
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def create_run(thread_id: str, body: RunCreateRequest, request: Request) -> RunResponse:
    """Create a background run (returns immediately)."""
    record = await start_run(body, thread_id, request)
    return _record_to_response(record)


@router.post("/{thread_id}/runs/stream")
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def stream_run(thread_id: str, body: RunCreateRequest, request: Request) -> StreamingResponse:
    """Create a run and stream events via SSE.

    The response includes a ``Content-Location`` header with the run's
    resource URL, matching the LangGraph Platform protocol.  The
    ``useStream`` React hook uses this to extract run metadata.
    """
    bridge = get_stream_bridge(request)
    run_mgr = get_run_manager(request)
    record = await start_run(body, thread_id, request)

    return StreamingResponse(
        sse_consumer(bridge, record, request, run_mgr),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            # LangGraph Platform includes run metadata in this header.
            # The SDK uses a greedy regex to extract the run id from this path,
            # so it must point at the canonical run resource without extra suffixes.
            "Content-Location": f"/api/threads/{thread_id}/runs/{record.run_id}",
        },
    )


@router.post("/{thread_id}/runs/wait", response_model=dict)
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def wait_run(thread_id: str, body: RunCreateRequest, request: Request) -> dict:
    """Create a run and block until it completes, returning the final state."""
    bridge = get_stream_bridge(request)
    run_mgr = get_run_manager(request)
    record = await start_run(body, thread_id, request)

    completed = True
    if record.task is not None:
        completed = await wait_for_run_completion(bridge, record, request, run_mgr)

    if delivery := await ndt_wait_response(record, request):
        return delivery

    if completed:
        checkpointer = get_checkpointer(request)
        config = {"configurable": {"thread_id": thread_id}}
        try:
            checkpoint_tuple = await checkpointer.aget_tuple(config)
            if checkpoint_tuple is not None:
                checkpoint = getattr(checkpoint_tuple, "checkpoint", {}) or {}
                channel_values = checkpoint.get("channel_values", {})
                return serialize_channel_values(channel_values)
        except Exception:
            logger.exception("Failed to fetch final state for run %s", record.run_id)

    return {"status": record.status.value, "error": record.error}


@router.get("/{thread_id}/runs", response_model=list[RunResponse])
@require_permission("runs", "read", owner_check=True, require_existing=True)
async def list_runs(thread_id: str, request: Request) -> list[RunResponse]:
    """List all runs for a thread."""
    user_id = await get_current_user(request)
    records = await _owned_runs(thread_id, user_id, request)
    records = [await _reconcile_run_delivery(record, request) for record in records]
    recoverable = await _recoverable_delivery_run(records, request)
    return [_record_to_response(r, can_resume_delivery=r.run_id == recoverable) for r in records]


@router.get("/{thread_id}/runs/{run_id}", response_model=RunResponse)
@require_permission("runs", "read", owner_check=True, require_existing=True)
async def get_run(thread_id: str, run_id: str, request: Request) -> RunResponse:
    """Get details of a specific run."""
    user_id = await get_current_user(request)
    record = await _owned_run(run_id, user_id, request)
    if record is None or record.thread_id != thread_id:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    record = await _reconcile_run_delivery(record, request)
    recoverable = None
    if record.assistant_id == "ndt" and record.status == RunStatus.error:
        records = await _owned_runs(thread_id, user_id, request)
        if records and records[0].run_id == run_id:
            recoverable = await _recoverable_delivery_run(records, request)
    return _record_to_response(record, can_resume_delivery=run_id == recoverable)


@router.get("/{thread_id}/runs/{run_id}/delivery")
@require_permission("runs", "read", owner_check=True, require_existing=True)
async def get_run_delivery(thread_id: str, run_id: str, request: Request) -> dict:
    owner = await get_current_user(request)
    record = await _owned_run(run_id, owner, request)
    if record is None or record.thread_id != thread_id:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return await run_delivery_response(record, request)


@router.post("/{thread_id}/runs/{run_id}/cancel")
@require_permission("runs", "cancel", owner_check=True, require_existing=True)
async def cancel_run(
    thread_id: str,
    run_id: str,
    request: Request,
    wait: bool = Query(default=False, description="Block until run completes after cancel"),
    action: Literal["interrupt", "rollback"] = Query(default="interrupt", description="Cancel action"),
) -> Response:
    """Cancel a running or pending run.

    - action=interrupt: Stop execution, keep current checkpoint (can be resumed)
    - action=rollback: Stop execution, revert to pre-run checkpoint state
    - wait=true: Block until the run fully stops, return 204
    - wait=false: Return immediately with 202
    """
    user_id = await get_current_user(request)
    record = await _owned_run(run_id, user_id, request)
    if record is None or record.thread_id != thread_id:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    from app.gateway.approval_service import cancel_execution
    _delivery_receipt(record)
    cancelled = await cancel_execution(record, request, action=action)
    if not cancelled:
        raise HTTPException(status_code=409, detail=_cancel_conflict_detail(run_id, record))

    if wait and record.task is not None:
        try:
            await record.task
        except asyncio.CancelledError:
            pass
        return Response(status_code=204)

    return Response(status_code=202)


@router.get("/{thread_id}/runs/{run_id}/join")
@require_permission("runs", "read", owner_check=True, require_existing=True)
async def join_run(thread_id: str, run_id: str, request: Request) -> StreamingResponse:
    """Join an existing run's SSE stream."""
    run_mgr = get_run_manager(request)
    user_id = await get_current_user(request)
    record = await _owned_run(run_id, user_id, request)
    if record is None or record.thread_id != thread_id:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    if record.store_only:
        raise HTTPException(status_code=409, detail=f"Run {run_id} is not active on this worker and cannot be streamed")

    bridge = get_stream_bridge(request)
    return StreamingResponse(
        sse_consumer(bridge, record, request, run_mgr),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# Register GET and POST as separate routes so each method gets a unique OpenAPI
# operationId. ``api_route(methods=["GET", "POST"])`` shares one route registration
# across both methods, which makes FastAPI emit the same ``operationId`` twice and
# warn about a duplicate operation id during OpenAPI generation.
@router.get("/{thread_id}/runs/{run_id}/stream", response_model=None)
@router.post("/{thread_id}/runs/{run_id}/stream", response_model=None)
@require_permission("runs", "read", owner_check=True, require_existing=True)
async def stream_existing_run(
    thread_id: str,
    run_id: str,
    request: Request,
    action: Literal["interrupt", "rollback"] | None = Query(default=None, description="Cancel action"),
    wait: int = Query(default=0, description="Block until cancelled (1) or return immediately (0)"),
):
    """Join an existing run's SSE stream (GET), or cancel-then-stream (POST).

    The LangGraph SDK's ``joinStream`` and ``useStream`` stop button both use
    ``POST`` to this endpoint.  When ``action=interrupt`` or ``action=rollback``
    is present the run is cancelled first; the response then streams any
    remaining buffered events so the client observes a clean shutdown.
    """
    run_mgr = get_run_manager(request)
    user_id = await get_current_user(request)
    record = await _owned_run(run_id, user_id, request)
    if record is None or record.thread_id != thread_id:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    if record.store_only and action is None:
        raise HTTPException(status_code=409, detail=f"Run {run_id} is not active on this worker and cannot be streamed")

    # Cancel if an action was requested (stop-button / interrupt flow)
    if action is not None:
        from app.gateway.approval_service import cancel_execution
        _delivery_receipt(record)
        cancelled = await cancel_execution(record, request, action=action)
        if not cancelled:
            raise HTTPException(status_code=409, detail=_cancel_conflict_detail(run_id, record))
        if wait and record.task is not None:
            try:
                await record.task
            except (asyncio.CancelledError, Exception):
                pass
            return Response(status_code=204)

    bridge = get_stream_bridge(request)
    return StreamingResponse(
        sse_consumer(bridge, record, request, run_mgr),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Messages / Events / Token usage endpoints
# ---------------------------------------------------------------------------


async def _public_history(rows, thread_id, request):
    # Older journals may identify the worker only as "subagent:temporary".
    # Determine its role from the authenticated run, including mixed-agent threads.
    run_ids = {row.get("run_id") for row in rows if str((row.get("metadata") or {}).get("caller", "")).startswith("subagent:")}
    ndt_runs = {}
    if run_ids:
        user = await get_current_user(request)
        manager = get_run_manager(request)
        for run_id in run_ids:
            run = await manager.get(run_id, user_id=user) if run_id else None
            ndt_runs[run_id] = run is None or run.thread_id != thread_id or run.assistant_id == "ndt"
    return [public_event_record(row, ndt_run=ndt_runs.get(row.get("run_id"))) for row in rows]


@router.get("/{thread_id}/messages")
@require_permission("runs", "read", owner_check=True, require_existing=True)
async def list_thread_messages(
    thread_id: str,
    request: Request,
    limit: int = Query(default=50, le=200),
    before_seq: int | None = Query(default=None),
    after_seq: int | None = Query(default=None),
) -> list[dict]:
    """Return displayable messages for a thread across all runs."""
    event_store = get_run_event_store(request)
    rows = await event_store.list_messages(thread_id, limit=limit, before_seq=before_seq, after_seq=after_seq)
    return await _public_history(rows, thread_id, request)


@router.get("/{thread_id}/runs/{run_id}/messages")
@require_permission("runs", "read", owner_check=True, require_existing=True)
async def list_run_messages(
    thread_id: str,
    run_id: str,
    request: Request,
    limit: int = Query(default=50, le=200, ge=1),
    before_seq: int | None = Query(default=None),
    after_seq: int | None = Query(default=None),
) -> dict:
    """Return paginated messages for a specific run.

    Response: { data: [...], has_more: bool }
    """
    event_store = get_run_event_store(request)
    rows = await event_store.list_messages_by_run(
        thread_id,
        run_id,
        limit=limit + 1,
        before_seq=before_seq,
        after_seq=after_seq,
    )
    data, has_more = trim_run_message_page(rows, limit=limit, after_seq=after_seq)
    return {"data": await _public_history(data, thread_id, request), "has_more": has_more}


@router.get("/{thread_id}/runs/{run_id}/events")
@require_permission("runs", "read", owner_check=True, require_existing=True)
async def list_run_events(
    thread_id: str,
    run_id: str,
    request: Request,
    event_types: str | None = Query(default=None),
    limit: int = Query(default=500, le=2000),
) -> list[dict]:
    """Return the full event stream for a run (debug/audit)."""
    event_store = get_run_event_store(request)
    types = event_types.split(",") if event_types else None
    rows = await event_store.list_events(thread_id, run_id, event_types=types, limit=limit)
    return await _public_history(rows, thread_id, request)


@router.get("/{thread_id}/token-usage", response_model=ThreadTokenUsageResponse)
@require_permission("threads", "read", owner_check=True, require_existing=True)
async def thread_token_usage(
    thread_id: str,
    request: Request,
    include_active: bool = Query(default=False, description="Include running run progress snapshots"),
) -> ThreadTokenUsageResponse:
    """Thread-level token usage aggregation."""
    run_store = get_run_store(request)
    if include_active:
        agg = await run_store.aggregate_tokens_by_thread(thread_id, include_active=True)
    else:
        agg = await run_store.aggregate_tokens_by_thread(thread_id)
    return ThreadTokenUsageResponse(thread_id=thread_id, **agg)
class ApprovalDecisionRequest(BaseModel):
    model_config = {"extra": "forbid"}
    option_id: Literal["once", "phase", "adjust", "stop"]
    revision: int = Field(ge=1)
    idempotency_key: str = Field(min_length=16, max_length=128)
    instruction: str = Field(default="", max_length=4000)


async def _approval_record(thread_id, run_id, request):
    owner = await get_current_user(request)
    if owner is None:
        raise HTTPException(401, "需要已登录账号才能访问执行授权。")
    record = await _owned_run(run_id, owner, request)
    if record is None or record.thread_id != thread_id or record.assistant_id != "ndt":
        raise HTTPException(404, "授权运行不存在。")
    return await _reconcile_run_delivery(record, request)


@router.get("/{thread_id}/runs/{run_id}/approvals")
@require_permission("runs", "read", owner_check=True, require_existing=True)
async def list_approvals(thread_id: str, run_id: str, request: Request):
    from app.gateway.approval_service import scoped_store
    from app.ndt.approvals import public_approval
    record = await _approval_record(thread_id, run_id, request)
    rows = await (await scoped_store(record)).list()
    return {"run_id": run_id, "status": record.status.value,
            "approvals": [public_approval(row) for row in rows]}


@router.post("/{thread_id}/runs/{run_id}/resume-delivery")
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def resume_run_delivery(thread_id: str, run_id: str, request: Request):
    from app.gateway.approval_service import resume_delivery, scoped_store
    from app.ndt.approval_store import ApprovalConflict
    record = await _approval_record(thread_id, run_id, request)
    try:
        return await resume_delivery(record, request, await scoped_store(record))
    except ApprovalConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{thread_id}/runs/{run_id}/approvals/{approval_id}/decision")
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def decide_approval(thread_id: str, run_id: str, approval_id: str, body: ApprovalDecisionRequest, request: Request):
    from app.gateway.approval_service import resume_authorized, scoped_store, validate_pending_proposal
    from app.gateway.deps import get_run_context
    from app.ndt.approval_store import ApprovalConflict
    from app.ndt.approvals import public_approval
    record = await _approval_record(thread_id, run_id, request)
    store = await scoped_store(record)
    try:
        if record.status in {RunStatus.error, RunStatus.interrupted, RunStatus.success, RunStatus.timeout}:
            previous = await store.get(approval_id)
            if previous["state"] != "decided" or previous["decision"] != {
                "option_id": body.option_id, "idempotency_key": body.idempotency_key, "instruction": body.instruction.strip()}:
                raise ApprovalConflict("该运行已结束，不能继续授权。")
        if body.option_id in {"once", "phase"}:
            await validate_pending_proposal(record, store, approval_id, get_run_context(request))
            pending = await store.get(approval_id)
            if pending["state"] == "pending" and body.option_id not in {option["id"] for option in public_approval(pending)["options"]}:
                raise ApprovalConflict("本次申请需由主智能体重新评估。")
        row = await store.decide(approval_id, **body.model_dump())
    except KeyError as exc:
        raise HTTPException(404, "授权申请不存在。") from exc
    except ApprovalConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    continuation = await resume_authorized(record, request, store)
    return {"approval": public_approval(row), **continuation}
