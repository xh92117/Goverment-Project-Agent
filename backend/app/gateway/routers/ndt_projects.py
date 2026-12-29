"""Authenticated Phase 1 NDT Project and Deliverable HTTP facade."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Annotated, Literal, NoReturn

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from app.gateway.docx_export import build_markdown_docx, docx_media_type
from app.gateway.project_store import make_project_store
from app.ndt.deliverables import CandidateRequest
from app.ndt.document_previews import DocumentPreviewResponse, DocumentPreviewSaveReceipt, SaveDocumentPreviewRequest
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
@router.get("/configuration")
async def get_ndt_configuration():
    from app.ndt.configuration import effective_ndt_config
    from deerflow.config.app_config import get_app_config

    return await asyncio.to_thread(effective_ndt_config, get_effective_user_id(), get_app_config())


class ExpertSkillsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skills: list[str] = Field(min_length=1, max_length=20)


@router.put("/experts/{expert_name}/skills")
async def update_ndt_expert_skills(expert_name: str, body: ExpertSkillsUpdate, request: Request):
    from app.gateway.admin import require_admin_user
    from app.gateway.routers.models import _load_raw_config, _write_raw_config
    from app.ndt.configuration import validate_ndt_assets
    from app.ndt.experts import validate_expert_skills
    from app.ndt.roles import EXPERT_SKILLS
    from deerflow.config.app_config import AppConfig, get_app_config
    from deerflow.config.subagents_config import SubagentOverrideConfig
    from deerflow.skills.storage import get_or_new_skill_storage

    await require_admin_user(request, resource="NDT expert skills")
    if expert_name not in EXPERT_SKILLS:
        raise HTTPException(status_code=404, detail="Unknown NDT expert")

    def save():
        current = get_app_config()
        candidate = current.model_copy(deep=True)
        override = candidate.subagents.agents.get(expert_name, SubagentOverrideConfig()).model_copy(deep=True)
        override.skills = list(dict.fromkeys(body.skills))
        candidate.subagents.agents[expert_name] = override
        experts = validate_ndt_assets(candidate, validate_skills=False)
        available = {skill.name: skill for skill in get_or_new_skill_storage(app_config=candidate).load_skills()}
        validate_expert_skills(experts[expert_name], available)
        path = AppConfig.resolve_config_path()
        raw = _load_raw_config(path)
        raw.setdefault("subagents", {}).setdefault("agents", {}).setdefault(expert_name, {})["skills"] = override.skills
        _write_raw_config(path, raw)
        return {"expert": expert_name, "skills": override.skills}

    try:
        return await asyncio.to_thread(save)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/projects/{project_id}/deliverable-templates")
async def list_ndt_deliverable_templates(project_id: str, kind: Literal["plan", "report"], purpose: Literal["display", "external_model"] = "display"):
    try:
        return await get_ndt_service().list_deliverable_templates(project_id, kind, purpose=purpose)
    except (NdtNotFoundError, NdtConflictError, NdtRepositoryError) as exc:
        _raise_domain_error(exc)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (ValueError, KeyError) as exc:
        raise HTTPException(422, "模板目录暂不可用，请重新读取") from exc


@router.post("/projects/{project_id}/deliverables/candidate")
async def create_ndt_candidate(project_id: str, body: CandidateRequest, idempotency_key: IdempotencyKey):
    try:
        return await get_ndt_service().create_candidate(project_id, body.kind, idempotency_key=idempotency_key,
                                                        template_reference=body.template_reference, published_result_id=body.published_result_id,
                                                        require_template=body.require_template)
    except (NdtNotFoundError, NdtConflictError, NdtRepositoryError) as exc:
        _raise_domain_error(exc)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (ValueError, KeyError) as exc:
        raise HTTPException(422, "模板引用无效或字段契约不匹配") from exc


@router.get("/deliverables/{deliverable_id}/versions/{version_id}/export")
async def export_ndt_draft(deliverable_id: str, version_id: str, format: Literal["md", "docx"] = "md"):
    try:
        markdown = await get_ndt_service().export_draft_markdown(deliverable_id, version_id)
        payload = markdown.encode("utf-8") if format == "md" else await asyncio.to_thread(build_markdown_docx, "NDT 草稿", markdown, allow_images=False)
        return Response(
            payload,
            media_type="text/markdown; charset=utf-8" if format == "md" else docx_media_type(),
            headers={"Content-Disposition": f'attachment; filename="ndt-draft.{format}"', "Cache-Control": "no-store", "X-Content-SHA256": hashlib.sha256(payload).hexdigest()},
        )
    except (NdtNotFoundError, NdtConflictError, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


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


@router.get("/projects/{project_id}/document-previews/{preview_id}", response_model=DocumentPreviewResponse)
async def get_ndt_document_preview(project_id: str, preview_id: str, thread_id: str) -> DocumentPreviewResponse:
    try:
        return await get_ndt_service().get_document_preview(project_id, thread_id, preview_id)
    except (NdtNotFoundError, NdtConflictError, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


@router.post("/projects/{project_id}/document-previews/{preview_id}/save", response_model=DocumentPreviewSaveReceipt)
async def save_ndt_document_preview(project_id: str, preview_id: str, body: SaveDocumentPreviewRequest,
                                    idempotency_key: IdempotencyKey) -> DocumentPreviewSaveReceipt:
    try:
        return await get_ndt_service().save_document_preview(project_id, preview_id, body, idempotency_key=idempotency_key)
    except (NdtNotFoundError, NdtConflictError, NdtRepositoryError) as exc:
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


@router.delete("/projects/{resource_id}", status_code=204)
async def delete_ndt_project(resource_id: str, expected_version: int):
    try:
        await get_ndt_service().delete_resource("project", resource_id, expected_version)
    except (NdtNotFoundError, NdtConflictError, NdtRepositoryError) as exc:
        _raise_domain_error(exc)


@router.delete("/deliverables/{resource_id}", status_code=204)
async def delete_ndt_deliverable(resource_id: str, expected_version: int):
    try:
        await get_ndt_service().delete_resource("deliverable", resource_id, expected_version)
    except (NdtNotFoundError, NdtConflictError, NdtRepositoryError) as exc:
        _raise_domain_error(exc)
