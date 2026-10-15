"""Administrator-only, content-free runtime diagnostics."""

import asyncio
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response

from app.gateway.deps import get_current_user_from_request
from deerflow.runtime.diagnostics import registry

router = APIRouter(prefix="/api/diagnostics", tags=["diagnostics"])


@router.get("/runtime")
async def runtime_diagnostics(request: Request, response: Response):
    # Unlike shared mutable resources, anonymous/auth-off mode cannot read
    # server-wide runtime observations. Internal channels are not admins.
    user = await get_current_user_from_request(request)
    if getattr(user, "system_role", None) != "admin":
        raise HTTPException(status_code=403, detail="Administrator privileges required.", headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    result = registry.snapshot()
    bridge = getattr(request.app.state, "stream_bridge", None)
    result["stream"] = bridge.diagnostics() if bridge is not None and hasattr(bridge, "diagnostics") else {"available": False}
    return result


@router.get("/runtime/history")
async def runtime_diagnostics_history(
    request: Request,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
):
    user = await get_current_user_from_request(request)
    if getattr(user, "system_role", None) != "admin":
        raise HTTPException(status_code=403, detail="Administrator privileges required.", headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    history = getattr(request.app.state, "runtime_diagnostics_history", None)
    unavailable = {"scope": "history", "storage": "unavailable", "items": [], "next_before_id": None}
    if history is None:
        return unavailable
    try:
        return await asyncio.to_thread(history.read, limit=limit, before_id=before_id)
    except Exception:
        return unavailable
