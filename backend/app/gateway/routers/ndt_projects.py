"""Authenticated Phase 1 NDT Project and Deliverable HTTP facade."""

from __future__ import annotations

from typing import Annotated, NoReturn

from fastapi import APIRouter, Header, HTTPException

from app.gateway.project_store import make_project_store
from app.ndt.repositories import NdtIdempotencyConflict, NdtRepository, NdtRepositoryError
from app.ndt.schemas import (
    NdtDeliverableCreateRequest,
    NdtDeliverablePatchRequest,
    NdtDeliverableResponse,
    NdtDeliverableVersionCreateRequest,
    NdtDeliverableVersionResponse,
    NdtProjectCreateRequest,
    NdtProjectPatchRequest,
    NdtProjectResponse,
)
from app.ndt.services import NdtConflictError, NdtNotFoundError, NdtProjectService
from deerflow.persistence.engine import get_session_factory
from deerflow.runtime.user_context import get_effective_user_id

router = APIRouter(prefix="/api/ndt", tags=["ndt"])
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)]


def get_ndt_service() -> NdtProjectService:
    """Build a request-scoped service from trusted auth context and storage."""

    session_factory = get_session_factory()
    if session_factory is None:
        raise HTTPException(status_code=503, detail="NDT persistence is not available.")
    owner_user_id = get_effective_user_id()
    return NdtProjectService(
        owner_user_id=owner_user_id,
        repository=NdtRepository(session_factory),
        project_store=make_project_store(owner_user_id),
    )


def _raise_domain_error(exc: Exception) -> NoReturn:
    if isinstance(exc, NdtNotFoundError):
        raise HTTPException(status_code=404, detail="NDT resource not found.") from exc
    if isinstance(exc, (NdtConflictError, NdtIdempotencyConflict, NdtRepositoryError)):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    raise exc


# Static collection and nested paths are registered before the dynamic
# /{id} routes so future additions cannot be shadowed by an identifier.
@router.get("/projects", response_model=list[NdtProjectResponse], summary="List NDT Projects")
async def list_ndt_projects() -> list[NdtProjectResponse]:
    try:
        return await get_ndt_service().list_projects()
    except (NdtNotFoundError, NdtConflictError, NdtIdempotencyConflict, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


@router.post("/projects", response_model=NdtProjectResponse, summary="Create NDT Project")
async def create_ndt_project(body: NdtProjectCreateRequest, idempotency_key: IdempotencyKey) -> NdtProjectResponse:
    try:
        return await get_ndt_service().create_project(body, idempotency_key=idempotency_key)
    except (NdtNotFoundError, NdtConflictError, NdtIdempotencyConflict, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


@router.get(
    "/projects/{project_id}/deliverables",
    response_model=list[NdtDeliverableResponse],
    summary="List NDT Deliverable Drafts",
)
async def list_ndt_deliverables(project_id: str) -> list[NdtDeliverableResponse]:
    try:
        return await get_ndt_service().list_deliverables(project_id)
    except (NdtNotFoundError, NdtConflictError, NdtIdempotencyConflict, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


@router.post(
    "/projects/{project_id}/deliverables",
    response_model=NdtDeliverableResponse,
    summary="Create NDT Deliverable Draft",
)
async def create_ndt_deliverable(
    project_id: str,
    body: NdtDeliverableCreateRequest,
    idempotency_key: IdempotencyKey,
) -> NdtDeliverableResponse:
    try:
        return await get_ndt_service().create_deliverable(project_id, body, idempotency_key=idempotency_key)
    except (NdtNotFoundError, NdtConflictError, NdtIdempotencyConflict, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


@router.get("/deliverables/{deliverable_id}/versions", response_model=list[NdtDeliverableVersionResponse], summary="List NDT Deliverable Versions")
async def list_ndt_deliverable_versions(deliverable_id: str) -> list[NdtDeliverableVersionResponse]:
    try:
        return await get_ndt_service().list_deliverable_versions(deliverable_id)
    except (NdtNotFoundError, NdtConflictError, NdtIdempotencyConflict, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


@router.post("/deliverables/{deliverable_id}/versions", response_model=NdtDeliverableVersionResponse, summary="Create NDT Deliverable Version")
async def create_ndt_deliverable_version(
    deliverable_id: str,
    body: NdtDeliverableVersionCreateRequest,
    idempotency_key: IdempotencyKey,
) -> NdtDeliverableVersionResponse:
    try:
        return await get_ndt_service().create_deliverable_version(
            deliverable_id,
            expected_version=body.expected_version,
            idempotency_key=idempotency_key,
        )
    except (NdtNotFoundError, NdtConflictError, NdtIdempotencyConflict, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


@router.get(
    "/deliverables/{deliverable_id}/versions/{version_id}",
    response_model=NdtDeliverableVersionResponse,
    summary="Get NDT Deliverable Version",
)
async def get_ndt_deliverable_version(deliverable_id: str, version_id: str) -> NdtDeliverableVersionResponse:
    try:
        return await get_ndt_service().get_deliverable_version(deliverable_id, version_id)
    except (NdtNotFoundError, NdtConflictError, NdtIdempotencyConflict, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


@router.get("/projects/{project_id}", response_model=NdtProjectResponse, summary="Get NDT Project")
async def get_ndt_project(project_id: str) -> NdtProjectResponse:
    try:
        return await get_ndt_service().get_project(project_id)
    except (NdtNotFoundError, NdtConflictError, NdtIdempotencyConflict, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


@router.patch("/projects/{project_id}", response_model=NdtProjectResponse, summary="Update NDT Project Metadata")
async def update_ndt_project(
    project_id: str,
    body: NdtProjectPatchRequest,
    idempotency_key: IdempotencyKey,
) -> NdtProjectResponse:
    try:
        return await get_ndt_service().update_project(project_id, body, idempotency_key=idempotency_key)
    except (NdtNotFoundError, NdtConflictError, NdtIdempotencyConflict, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


@router.get("/deliverables/{deliverable_id}", response_model=NdtDeliverableResponse, summary="Get NDT Deliverable Draft")
async def get_ndt_deliverable(deliverable_id: str) -> NdtDeliverableResponse:
    try:
        return await get_ndt_service().get_deliverable(deliverable_id)
    except (NdtNotFoundError, NdtConflictError, NdtIdempotencyConflict, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


@router.patch("/deliverables/{deliverable_id}", response_model=NdtDeliverableResponse, summary="Update NDT Deliverable Draft")
async def update_ndt_deliverable(
    deliverable_id: str,
    body: NdtDeliverablePatchRequest,
    idempotency_key: IdempotencyKey,
) -> NdtDeliverableResponse:
    try:
        return await get_ndt_service().update_deliverable(deliverable_id, body, idempotency_key=idempotency_key)
    except (NdtNotFoundError, NdtConflictError, NdtIdempotencyConflict, NdtRepositoryError) as exc:
        _raise_domain_error(exc)
