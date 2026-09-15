"""Phase 2 standards ingestion, publication and authorized fixed-version reads."""

import asyncio
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Query, Request

from app.gateway.admin import require_admin_user
from app.ndt.kb.schemas import GenerationActivation, LicenseUpdate, StandardImport
from app.ndt.kb.service import StandardsService
from deerflow.knowledge.generations import GenerationConflict
from deerflow.runtime.user_context import get_effective_user_id

router = APIRouter(prefix="/api/ndt/standards", tags=["ndt-standards"])
Scope = Literal["private", "public"]
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200, pattern=r"\S")]


async def _service(request: Request, scope: Scope, *, write: bool = False) -> StandardsService:
    if write and scope == "public":
        await require_admin_user(request, resource="the public standards library")
    return StandardsService(owner=get_effective_user_id(), scope=scope)


async def _run(function, *args, **kwargs):
    try:
        return await asyncio.to_thread(function, *args, **kwargs)
    except GenerationConflict as error:
        raise HTTPException(409, str(error)) from error
    except (KeyError, FileNotFoundError) as error:
        raise HTTPException(404, "Standard or generation not found") from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@router.get("")
async def catalog(request: Request, scope: Scope = "private", generation: str | None = None):
    service = await _service(request, scope)
    return await _run(service.catalog, generation)


@router.post("/builds")
async def build(body: StandardImport, request: Request, idempotency_key: Key, scope: Scope = "private"):
    service = await _service(request, scope, write=True)
    return await _run(service.build, body, idempotency_key)


@router.post("/activation")
async def activate(body: GenerationActivation, request: Request, idempotency_key: Key, scope: Scope = "private"):
    service = await _service(request, scope, write=True)
    return await _run(service.activate, body.generation, expected_version=body.expected_version, key=idempotency_key)


@router.get("/clauses/{clause_id}")
async def read_clause(clause_id: str, request: Request, generation: str = Query(min_length=1), scope: Scope = "private"):
    service = await _service(request, scope)
    return await _run(service.read_clause, clause_id, generation)


@router.get("/clauses/{clause_id}/export")
async def export_clause(clause_id: str, request: Request, generation: str = Query(min_length=1), scope: Scope = "private"):
    service = await _service(request, scope)
    return await _run(service.read_clause, clause_id, generation, purpose="export")


@router.get("/{standard_id}/clauses")
async def clauses(standard_id: str, request: Request, generation: str = Query(min_length=1), scope: Scope = "private"):
    service = await _service(request, scope)
    return await _run(service.clauses, standard_id, generation)


@router.patch("/{standard_id}/license")
async def update_license(standard_id: str, body: LicenseUpdate, request: Request, idempotency_key: Key, scope: Scope = "private"):
    service = await _service(request, scope, write=True)
    return await _run(service.update_license, standard_id, body.license, expected_version=body.expected_version, key=idempotency_key)
