"""Stateless runs endpoints -- stream and wait without a pre-existing thread.

These endpoints auto-create a temporary thread when no ``thread_id`` is
supplied in the request body.  When a ``thread_id`` **is** provided, it
is reused so that conversation history is preserved across calls.
"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.gateway.authz import require_permission
from app.gateway.deps import get_checkpointer, get_run_event_store, get_run_manager, get_run_store, get_stream_bridge, get_thread_store
from app.gateway.pagination import trim_run_message_page
from app.gateway.routers.thread_runs import RunCreateRequest, _owned_run, ndt_wait_response, run_delivery_response
from app.gateway.services import sse_consumer, start_run, wait_for_run_completion
from deerflow.runtime import serialize_channel_values
from deerflow.runtime.serialization import public_event_record

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/runs", tags=["runs"])


async def _resolve_thread_id(body: RunCreateRequest, request: Request) -> str:
    """Resolve a new thread or authorize reuse of an existing one."""
    thread_id = (body.config or {}).get("configurable", {}).get("thread_id")
    if thread_id:
        resolved = str(thread_id)
        user = getattr(request.state, "user", None)
        user_id = str(user.id) if user is not None else "default"
        allowed = await get_thread_store(request).check_access(
            resolved,
            user_id,
            require_existing=True,
        )
        if not allowed:
            raise HTTPException(status_code=404, detail=f"Thread {resolved} not found")
        return resolved
    return str(uuid.uuid4())


@router.post("/stream")
@require_permission("runs", "create")
async def stateless_stream(body: RunCreateRequest, request: Request) -> StreamingResponse:
    """Create a run and stream events via SSE.

    If ``config.configurable.thread_id`` is provided, the run is created
    on the given thread so that conversation history is preserved.
    Otherwise a new temporary thread is created.
    """
    thread_id = await _resolve_thread_id(body, request)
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
            "Content-Location": f"/api/threads/{thread_id}/runs/{record.run_id}",
        },
    )


@router.post("/wait", response_model=dict)
@require_permission("runs", "create")
async def stateless_wait(body: RunCreateRequest, request: Request) -> dict:
    """Create a run and block until completion.

    If ``config.configurable.thread_id`` is provided, the run is created
    on the given thread so that conversation history is preserved.
    Otherwise a new temporary thread is created.
    """
    thread_id = await _resolve_thread_id(body, request)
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


# ---------------------------------------------------------------------------
# Run-scoped read endpoints
# ---------------------------------------------------------------------------


async def _resolve_run(run_id: str, request: Request) -> dict:
    """Fetch run by run_id with user ownership check. Raises 404 if not found."""
    run_store = get_run_store(request)
    try:
        record = await run_store.get(run_id)  # user_id=AUTO filters by contextvar
    except Exception as exc:
        logger.warning("Could not read run %s", run_id, exc_info=True)
        raise HTTPException(503, "运行记录暂不可读取，交付状态未知，请稍后重试。") from exc
    if record is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return record


@router.get("/{run_id}/messages")
@require_permission("runs", "read")
async def run_messages(
    run_id: str,
    request: Request,
    limit: int = Query(default=50, le=200, ge=1),
    before_seq: int | None = Query(default=None),
    after_seq: int | None = Query(default=None),
) -> dict:
    """Return paginated messages for a run (cursor-based).

    Pagination:
    - after_seq: messages with seq > after_seq (forward)
    - before_seq: messages with seq < before_seq (backward)
    - neither: latest messages

    Response: { data: [...], has_more: bool }
    """
    run = await _resolve_run(run_id, request)
    event_store = get_run_event_store(request)
    rows = await event_store.list_messages_by_run(
        run["thread_id"],
        run_id,
        limit=limit + 1,
        before_seq=before_seq,
        after_seq=after_seq,
    )
    data, has_more = trim_run_message_page(rows, limit=limit, after_seq=after_seq)
    return {"data": [public_event_record(row, ndt_run=run.get("assistant_id") == "ndt") for row in data], "has_more": has_more}


@router.get("/{run_id}/delivery")
@require_permission("runs", "read")
async def run_delivery(run_id: str, request: Request) -> dict:
    stored = await _resolve_run(run_id, request)
    record = await _owned_run(run_id, stored.get("user_id"), request)
    if record is None or record.thread_id != stored["thread_id"]:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return await run_delivery_response(record, request)
