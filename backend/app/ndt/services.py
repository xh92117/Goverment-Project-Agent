"""NDT domain operations shared by the HTTP facade and later agent tools.

The service is intentionally unaware of FastAPI routes. It receives a
server-derived owner and the shared Project store, then keeps NDT authority in
the application database rather than legacy generic Project metadata.
"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from datetime import UTC, datetime
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from app.gateway.project_store import ProjectResponse, ProjectStore
from app.ndt.deliverables import candidate_markdown
from app.ndt.document_previews import DocumentPreviewResponse, DocumentPreviewSaveReceipt, SaveDocumentPreviewRequest
from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.schemas import LibraryReference
from app.ndt.models import NdtDeletedResourceRow, NdtDeliverableRow, NdtDeliverableVersionRow, NdtEvidenceRefRow, NdtProjectProfileRow, NdtPublishedAnalysisResultRow
from app.ndt.repositories import NdtIdempotencyConflict, NdtReportValidationError, NdtRepository, NdtRepositoryError
from app.ndt.schemas import (
    NDT_PROJECT_TYPE,
    NDT_PROJECT_TYPES,
    NdtDeliverableCreateRequest,
    NdtDeliverablePatchRequest,
    NdtDeliverableResponse,
    NdtDeliverableVersionResponse,
    NdtProjectCreateRequest,
    NdtProjectMetadata,
    NdtProjectPatchRequest,
    NdtProjectResponse,
    NdtProjectType,
    NdtPublishedAnalysisResultResponse,
)
from deerflow.persistence.engine import get_session_factory


class NdtNotFoundError(RuntimeError):
    """An owner-scoped resource does not exist or is not visible to this user."""


class NdtConflictError(RuntimeError):
    """A safe business conflict, including stale optimistic writes."""


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _request_hash(payload: dict) -> str:
    return canonical_json_hash(payload)


def published_result_response(row: NdtPublishedAnalysisResultRow) -> NdtPublishedAnalysisResultResponse:
    snapshot = row.snapshot_json
    provenance = snapshot.get("provenance") if isinstance(snapshot.get("provenance"), dict) else {}
    request = provenance.get("request") if isinstance(provenance.get("request"), dict) else {}
    metrics = snapshot.get("vendor_result") if isinstance(snapshot.get("vendor_result"), dict) else {}
    warnings = snapshot.get("warnings") if isinstance(snapshot.get("warnings"), list) else []
    record_results = snapshot.get("record_results") if isinstance(snapshot.get("record_results"), list) else []
    return NdtPublishedAnalysisResultResponse(
        published_result_id=row.published_result_id,
        project_id=row.project_id,
        source_project_id=row.source_project_id,
        source_analysis_id=row.source_analysis_id,
        source_result_id=row.source_result_id,
        title=row.title,
        software_id=str(provenance.get("software_id") or "unknown-sdk"),
        recipe_id=str(request.get("recipe_id") or provenance.get("recipe_id") or "unknown"),
        recipe_version=str(request.get("recipe_version") or provenance.get("recipe_version") or "unknown"),
        adapter_version=snapshot.get("adapter_version") if isinstance(snapshot.get("adapter_version"), str) else None,
        metrics=metrics,
        warnings=[str(value) for value in warnings],
        record_result_count=len(record_results),
        source_result_hash=row.source_result_hash,
        published_at=_iso(row.published_at),
    )


class NdtProjectService:
    """Phase 1 owner-scoped Project and Deliverable operations."""

    def __init__(self, *, owner_user_id: str, repository: NdtRepository, project_store: ProjectStore) -> None:
        self._owner_user_id = str(owner_user_id)
        self._repository = repository
        self._project_store = project_store

    async def _deleted(self, kind: str, resource_id: str) -> bool:
        async with self._repository._sf() as session:
            return await session.get(NdtDeletedResourceRow, (self._owner_user_id, kind, resource_id)) is not None

    async def delete_resource(self, kind: str, resource_id: str, expected_version: int) -> None:
        if await self._deleted(kind, resource_id):
            if kind == "project":
                from app.ndt.memory.service import delete_memory_resources
                await delete_memory_resources(self._repository._sf, owner=self._owner_user_id, kind="project", resource_id=resource_id)
            return
        resource = await (self.get_project(resource_id) if kind == "project" else self.get_deliverable(resource_id))
        if resource.version != expected_version:
            raise NdtConflictError("资源已更新，请重新读取后删除。")
        async with self._repository._sf() as session:
            session.add(NdtDeletedResourceRow(owner_user_id=self._owner_user_id, kind=kind, resource_id=resource_id))
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                if await session.get(NdtDeletedResourceRow, (self._owner_user_id, kind, resource_id)) is None:
                    raise
        if kind == "project":
            from app.ndt.memory.service import delete_memory_resources
            await delete_memory_resources(self._repository._sf, owner=self._owner_user_id, kind="project", resource_id=resource_id)

    async def list_projects(self) -> list[NdtProjectResponse]:
        responses: list[NdtProjectResponse] = []
        for profile in await self._repository.list_project_profiles(self._owner_user_id):
            if await self._deleted("project", profile.project_id):
                continue
            try:
                project = self._project_store.get_owned(profile.project_id)
                responses.append(self._project_response(profile, project))
            except NdtNotFoundError:
                continue
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
        return responses

    async def create_project(self, body: NdtProjectCreateRequest, *, idempotency_key: str) -> NdtProjectResponse:
        metadata = body.metadata.model_dump(mode="json")
        payload = {"name": body.name, "project_id": body.project_id, "metadata": metadata}
        request_hash = _request_hash(payload)
        operation = "ndt.project.create"
        project_id = (
            body.project_id
            or uuid5(
                NAMESPACE_URL,
                f"{self._owner_user_id}:{operation}:{idempotency_key}",
            ).hex
        )
        claim = await self._repository.claim_project_create_intent(
            self._owner_user_id,
            operation,
            idempotency_key,
            request_hash=request_hash,
            project_id=project_id,
        )
        if not claim.claimed and claim.record.state == "completed":
            if not isinstance(claim.record.response_json, dict):
                raise NdtRepositoryError("Completed project request has no replay response.")
            return NdtProjectResponse.model_validate(claim.record.response_json)

        project_type = NDT_PROJECT_TYPE if isinstance(body.metadata, NdtProjectMetadata) else "ndt"
        project = self._ensure_project_identity(project_id, body.name, project_type)
        result = await self._repository.finalize_project_create_intent(
            self._owner_user_id,
            operation,
            idempotency_key,
            request_hash=request_hash,
            project_id=project_id,
            project_type=project_type,
            metadata_schema_version=body.metadata.schema_version,
            metadata_json=metadata,
            status="draft",
            response_json_factory=lambda profile: self._project_response(profile, project).model_dump(mode="json"),
        )
        return NdtProjectResponse.model_validate(self._success_json(result.response_json))

    async def get_project(self, project_id: str) -> NdtProjectResponse:
        if await self._deleted("project", project_id):
            raise NdtNotFoundError("NDT project deleted.")
        profile = await self._repository.get_project_profile(self._owner_user_id, project_id)
        if profile is None:
            raise NdtNotFoundError("NDT project not found.")
        project = self._project_store.get_owned(project_id)
        return self._project_response(profile, project)

    async def require_plan_version(self, project_id: str, version_id: str) -> NdtDeliverableVersionRow:
        await self.get_project(project_id)
        version = await self._repository.get_plan_version(self._owner_user_id, project_id, version_id)
        if version is None or await self._deleted("deliverable", version.deliverable_id):
            raise NdtNotFoundError("Plan version is not available in this project.")
        return version

    async def read_and_pin_standard_evidence(self, project_id: str, reference, *, source_type: Literal["general", "standard"] | None = None,
                                             include=(), image_key=None, applicability=None) -> tuple[dict, str]:
        """Retain an owner/project-scoped evidence snapshot without storing clause text."""
        from app.ndt.kb.retrieval import read_evidence
        from app.ndt.kb.schemas import EvidenceRead

        await self.get_project(project_id)
        if source_type == "standard":
            from app.ndt.kb.runtime import read_standard_evidence
            result = await asyncio.to_thread(read_standard_evidence, self._owner_user_id, reference,
                                             include=include, image_key=image_key, applicability=applicability)
        else:
            read_options = {"source_type": source_type} if source_type else {}
            result = await asyncio.to_thread(
                read_evidence, self._owner_user_id, EvidenceRead(reference=reference, purpose="external_model"),
                **read_options,
            )
        metadata = result["metadata"]
        snapshot = {
            "reference": result["reference"],
            "current_status": result["current_status"],
            "document_status": {key: metadata.get(key) for key in ("status", "status_source", "status_checked_on")},
            "warnings": result["warnings"],
            "standard_number": metadata.get("standard_number"),
            "edition": metadata.get("edition"),
            "clause_number": metadata.get("number"),
        }
        if source_type == "standard" and (location := result.get("location")):
            snapshot["location"] = {key: location[key] for key in (
                "clause_number", "heading_path", "page", "source_page", "source_page_end", "printed_page_label",
            ) if key in location}
        row = await self._repository.create_evidence_ref(
            self._owner_user_id,
            project_id,
            scope=reference.scope,
            source_hash=reference.source_sha256,
            access_policy="authorized_external_model_read",
            evidence_schema_version=reference.schema_version,
            snapshot_json=snapshot,
            standard_code=metadata.get("standard_number"),
            standard_version=metadata.get("edition"),
            clause_locator=metadata.get("number"),
            index_generation=reference.generation,
        )
        return result, row.evidence_ref_id

    async def update_project(
        self,
        project_id: str,
        body: NdtProjectPatchRequest,
        *,
        idempotency_key: str,
    ) -> NdtProjectResponse:
        await self.get_project(project_id)
        metadata_json = body.metadata.model_dump(mode="json") if body.metadata is not None else None
        request_hash = _request_hash({"project_id": project_id, **body.model_dump(mode="json")})
        operation = "ndt.project.update"

        def apply_legacy_project() -> ProjectResponse:
            if body.name is None:
                return self._project_store.get_owned(project_id)
            return self._project_store.patch_legacy_owned(project_id, name=body.name)

        def response_json(profile: NdtProjectProfileRow, legacy_project: object) -> dict:
            if not isinstance(legacy_project, ProjectResponse):
                raise NdtRepositoryError("Project identity update returned an invalid record.")
            return self._project_response(profile, legacy_project).model_dump(mode="json")

        result = await self._repository.update_project_profile_idempotently(
            self._owner_user_id,
            project_id,
            expected_revision=body.expected_version,
            metadata_json=metadata_json,
            operation=operation,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            apply_legacy_project=apply_legacy_project,
            response_json_factory=response_json,
        )
        self._raise_project_write_failure(result.outcome)
        return NdtProjectResponse.model_validate(self._success_json(result.response_json))

    async def list_deliverable_heads(self, project_id: str) -> list[NdtDeliverableRow]:
        await self.get_project(project_id)
        rows = await self._repository.list_deliverables(self._owner_user_id, project_id)
        return [row for row in rows if not await self._deleted("deliverable", row.deliverable_id)]

    async def list_deliverables(self, project_id: str) -> list[NdtDeliverableResponse]:
        return [await self._deliverable_response(row) for row in await self.list_deliverable_heads(project_id)]

    async def list_published_results(self, project_id: str) -> list[NdtPublishedAnalysisResultResponse]:
        await self.get_project(project_id)
        rows = await self._repository.list_published_analysis_results(self._owner_user_id, project_id)
        return [published_result_response(row) for row in rows]

    async def list_deliverable_templates(self, project_id: str, kind: str, *, purpose: Literal["display", "external_model"] = "display") -> dict:
        await self.get_project(project_id)
        from app.ndt.kb.templates import available_templates
        return await asyncio.to_thread(available_templates, self._owner_user_id, kind, purpose=purpose)

    async def resolve_deliverable_template(self, project_id: str, kind: Literal["plan", "report"], template_reference: LibraryReference | None = None,
                                           *, purpose: Literal["display", "external_model"] = "external_model") -> dict:
        await self.get_project(project_id)
        from app.ndt.kb.templates import resolve_template
        return await asyncio.to_thread(resolve_template, self._owner_user_id, kind, template_reference, purpose=purpose)

    async def create_candidate(self, project_id: str, kind: Literal["plan", "report"], *, idempotency_key: str, template_reference: LibraryReference | None = None,
                               published_result_id: str | None = None, require_template: bool = False) -> NdtDeliverableResponse:
        from app.ndt.kb.templates import render_template, resolve_template

        project = await self.get_project(project_id)
        resolution = await asyncio.to_thread(resolve_template, self._owner_user_id, kind, template_reference, purpose="display")
        if resolution["status"] == "missing" and require_template:
            raise NdtConflictError("没有可用的知识库模板，请通过智能体编制。")

        template = resolution.get("template")
        if published_result_id is not None:
            result = await self._repository.get_published_analysis_result(self._owner_user_id, project_id, published_result_id)
            if result is None:
                raise NdtNotFoundError("Published NDT result not found in this project.")
            published = [published_result_response(result)]
        else:
            published = await self.list_published_results(project_id) if template else []

        published_ids = [published_result_id] if published_result_id else []
        evidence_ids = []
        if template:
            results = {item.published_result_id: item.model_dump(mode="json") for item in published}
            # Only explicitly published business facts can populate result/equipment fields.
            equipment = {item.published_result_id: item.metrics.get("equipment", {}) for item in published}
            if published_result_id:
                results["current"] = results[published_result_id]
                equipment["current"] = equipment[published_result_id]
            sources = {"project": project.model_dump(mode="json"), "result": results, "equipment": equipment, "evidence": {}}
            for field in template["contract"]["fields"]:
                source_id = field["source_key"].split(".")[0]
                if field["source"] in {"result", "equipment"} and source_id != "current" and source_id in results:
                    published_ids.append(source_id)
                if field["source"] == "evidence":
                    from app.ndt.kb.retrieval import read_evidence
                    from app.ndt.kb.schemas import EvidenceRead
                    retained = await self._repository.get_evidence_ref(self._owner_user_id, project_id, source_id)
                    if retained:
                        evidence = await asyncio.to_thread(read_evidence, self._owner_user_id,
                            EvidenceRead(reference=retained.snapshot_json["reference"], purpose="display"))
                        sources["evidence"][source_id] = {"content": evidence["content"], "metadata": evidence["metadata"]}
                        evidence_ids.append(source_id)
            content = render_template(template, sources)
        else:
            content = candidate_markdown(kind)
        body = NdtDeliverableCreateRequest(kind=kind, title="无损检测方案候选稿" if kind == "plan" else "无损检测报告候选稿", content=content,
                                          template_reference=LibraryReference.model_validate(template["reference"]) if template else None,
                                          published_result_ids=sorted(set(published_ids)), evidence_ref_ids=sorted(set(evidence_ids)))
        return await self.create_deliverable(project_id, body, idempotency_key=idempotency_key)

    async def export_draft_markdown(self, deliverable_id: str, version_id: str) -> str:
        version = await self.get_deliverable_version(deliverable_id, version_id)
        if hashlib.sha256(version.content.encode("utf-8")).hexdigest() != version.content_hash:
            raise NdtConflictError("Draft content integrity check failed.")
        # Source links remain attached to the immutable version for auditing.
        # Export only the business document authored by the report/plan expert.
        return version.content

    async def preflight_report(self, project_id, body, *, idempotency_key, deliverable_id=None):
        """Resolve inherited fields before requesting approval, without claiming a write."""
        await self.get_project(project_id)
        operation = "ndt.deliverable.update" if deliverable_id else "ndt.deliverable.create"
        if await self._repository.get_idempotency(self._owner_user_id, operation, idempotency_key) is not None:
            # Existing outcomes/conflicts belong to the normal idempotency path.
            return
        if deliverable_id:
            row = await self.get_deliverable(deliverable_id)
            if row.project_id != project_id:
                raise PermissionError("Draft belongs to another project")
            if row.kind != "report":
                return
            version = await self.get_current_deliverable_version(deliverable_id)
            if row.version != body.expected_version or version.version != row.version:
                raise NdtReportValidationError(["saved_version_changed"])
            content = version.content if body.content is None else body.content
            title = row.title if body.title is None else body.title
            result_ids = version.analysis_result_ids if body.analysis_result_ids is None else body.analysis_result_ids
            published_ids = version.published_result_ids if body.published_result_ids is None else body.published_result_ids
        else:
            if body.kind != "report":
                return
            content, title = body.content, body.title
            result_ids, published_ids = body.analysis_result_ids, body.published_result_ids
        await self._repository.preflight_report(self._owner_user_id, project_id, content=content, title=title,
            result_ids=result_ids, published_result_ids=published_ids, deliverable_id=deliverable_id)

    async def create_deliverable(
        self,
        project_id: str,
        body: NdtDeliverableCreateRequest,
        *,
        idempotency_key: str,
        enforce_report_policy: bool = False,
        preview_scope: tuple[str, str] | None = None,
        expected_registered_specimens: tuple[str, ...] | None = None,
        creation_receipt: dict | None = None,
    ) -> NdtDeliverableResponse:
        await self.get_project(project_id)
        request_hash = _request_hash({"project_id": project_id, **body.model_dump(mode="json"),
                                      **({"preview_scope": preview_scope} if preview_scope else {}),
                                      **({"registered_specimens": sorted(expected_registered_specimens)}
                                         if expected_registered_specimens is not None else {})})
        result = await self._repository.create_deliverable_idempotently(
            self._owner_user_id,
            project_id,
            deliverable_type=body.kind,
            title=body.title,
            content=body.content,
            analysis_result_ids=body.analysis_result_ids,
            published_result_ids=body.published_result_ids,
            source_plan_version_id=body.source_plan_version_id,
            evidence_ref_ids=body.evidence_ref_ids,
            template_reference=body.template_reference.model_dump() if body.template_reference else None,
            operation="ndt.deliverable.create",
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            enforce_report_policy=enforce_report_policy,
            preview_scope=preview_scope,
            expected_registered_specimens=expected_registered_specimens,
            response_json_factory=lambda row, version: self._deliverable_response_from_version(row, version).model_dump(mode="json"),
        )
        response = NdtDeliverableResponse.model_validate(self._success_json(result.response_json))
        if creation_receipt is not None:
            creation_receipt["outcome"] = result.outcome
        return response

    async def get_deliverable(self, deliverable_id: str) -> NdtDeliverableResponse:
        if await self._deleted("deliverable", deliverable_id):
            raise NdtNotFoundError("NDT deliverable deleted.")
        row = await self._repository.get_deliverable_by_id(self._owner_user_id, deliverable_id)
        if row is None:
            raise NdtNotFoundError("NDT deliverable not found.")
        await self.get_project(row.project_id)
        return await self._deliverable_response(row)

    async def update_deliverable(
        self,
        deliverable_id: str,
        body: NdtDeliverablePatchRequest,
        *,
        idempotency_key: str,
        enforce_report_policy: bool = False,
        preview_scope: tuple[str, str] | None = None,
        expected_registered_specimens: tuple[str, ...] | None = None,
    ) -> NdtDeliverableResponse:
        if await self._deleted("deliverable", deliverable_id):
            raise NdtNotFoundError("NDT deliverable deleted.")
        row = await self._repository.get_deliverable_by_id(self._owner_user_id, deliverable_id)
        if row is None:
            raise NdtNotFoundError("NDT deliverable not found.")
        await self.get_project(row.project_id)
        request_hash = _request_hash({"deliverable_id": deliverable_id, **body.model_dump(mode="json"),
                                      **({"preview_scope": preview_scope} if preview_scope else {}),
                                      **({"registered_specimens": sorted(expected_registered_specimens)}
                                         if expected_registered_specimens is not None else {})})
        result = await self._repository.update_deliverable_idempotently(
            self._owner_user_id,
            row.project_id,
            deliverable_id,
            expected_revision=body.expected_version,
            title=body.title,
            content=body.content,
            analysis_result_ids=body.analysis_result_ids,
            published_result_ids=body.published_result_ids,
            source_plan_version_id=body.source_plan_version_id,
            source_plan_version_supplied="source_plan_version_id" in body.model_fields_set,
            evidence_ref_ids=body.evidence_ref_ids,
            operation="ndt.deliverable.update",
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            enforce_report_policy=enforce_report_policy,
            preview_scope=preview_scope,
            expected_registered_specimens=expected_registered_specimens,
            response_json_factory=lambda head, version, _results, _published, _source_plan, _evidence: self._deliverable_response_from_version(head, version).model_dump(mode="json"),
        )
        self._raise_deliverable_write_failure(result.outcome)
        return NdtDeliverableResponse.model_validate(self._success_json(result.response_json))

    async def _document_preview(self, project_id, thread_id, preview_id):
        await self.get_project(project_id)
        row = await self._repository.get_document_preview(self._owner_user_id, project_id, thread_id, preview_id)
        if row is None:
            raise NdtNotFoundError("Document preview is unavailable.")
        return row

    async def get_document_preview(self, project_id: str, thread_id: str, preview_id: str) -> DocumentPreviewResponse:
        row = await self._document_preview(project_id, thread_id, preview_id)
        base = row.references_json.get("base_report")
        base_current = False
        if base and row.saved_json is None:
            try:
                head = await self._deliverable_head_or_raise(base["deliverable_id"])
            except NdtNotFoundError:
                pass
            else:
                base_current = (head.project_id == project_id and head.deliverable_type == "report" and head.status == "draft"
                                and head.current_version_id == base["version_id"] and head.revision == base["version"])
        return DocumentPreviewResponse(preview_id=row.preview_id, content_hash=row.content_hash,
                                       base_report=base, base_report_current=base_current, saved=row.saved_json)

    async def project_evidence_is_current(self, project_id: str, evidence_ref_ids: list[str]) -> bool:
        evidence = await self._repository.get_project_preview_evidence(self._owner_user_id, project_id, evidence_ref_ids)
        if len(evidence) != len(evidence_ref_ids):
            return False
        return not evidence or not await asyncio.to_thread(self._evidence_revalidation_reasons, evidence)

    async def save_document_preview(self, project_id: str, preview_id: str, body: SaveDocumentPreviewRequest,
                                    *, idempotency_key: str) -> DocumentPreviewSaveReceipt:
        row = await self._document_preview(project_id, body.thread_id, preview_id)
        scope = (body.thread_id, preview_id)
        refs = row.references_json
        if row.saved_json is None and not await self.project_evidence_is_current(project_id, refs["evidence_ref_ids"]):
            raise NdtConflictError("The report preview references have changed. Generate a fresh preview.")
        fields = {"title": body.title, "content": body.content, "source_plan_version_id": refs["source_plan_version_id"],
                  "evidence_ref_ids": refs["evidence_ref_ids"], "published_result_ids": refs["published_result_ids"]}
        if body.operation == "create":
            await self.create_deliverable(project_id, NdtDeliverableCreateRequest(kind="report", template_reference=refs.get("template_reference"), **fields),
                                          idempotency_key=idempotency_key, preview_scope=scope)
        else:
            base = refs.get("base_report")
            if not base:
                raise NdtConflictError("This preview has no verified original report to update.")
            if row.saved_json is None and (reference := refs.get("template_reference")):
                selected = LibraryReference.model_validate(reference)
                version = await self.get_deliverable_version(base["deliverable_id"], base["version_id"])
                if selected != version.template_reference:
                    raise NdtConflictError("预览使用了不同的模板，请将预览另存为新报告。")
                try:
                    await self.resolve_deliverable_template(project_id, "report", selected)
                except (PermissionError, ValueError, KeyError) as exc:
                    raise NdtConflictError("报告预览所用模板已不可用，请重新生成预览。") from exc
            await self.update_deliverable(base["deliverable_id"], NdtDeliverablePatchRequest(expected_version=base["version"],
                analysis_result_ids=[], **fields), idempotency_key=idempotency_key, preview_scope=scope)
        saved = await self._document_preview(project_id, body.thread_id, preview_id)
        return DocumentPreviewSaveReceipt.model_validate(saved.saved_json)

    async def list_deliverable_versions(self, deliverable_id: str) -> list[NdtDeliverableVersionResponse]:
        row = await self._deliverable_head_or_raise(deliverable_id)
        versions = await self._repository.list_deliverable_versions(
            self._owner_user_id,
            row.project_id,
            row.deliverable_id,
        )
        return [await self._version_with_lineage(version) for version in versions]

    async def create_deliverable_version(
        self,
        deliverable_id: str,
        *,
        expected_version: int,
        idempotency_key: str,
    ) -> NdtDeliverableVersionResponse:
        row = await self._deliverable_head_or_raise(deliverable_id)
        request_hash = _request_hash({"deliverable_id": deliverable_id, "expected_version": expected_version})
        result = await self._repository.create_deliverable_version_idempotently(
            self._owner_user_id,
            row.project_id,
            deliverable_id,
            expected_revision=expected_version,
            operation="ndt.deliverable.version.create",
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            response_json_factory=lambda _head, version, results, published, source_plan, evidence: self._version_response(version, results, published, source_plan, evidence).model_dump(mode="json"),
        )
        self._raise_deliverable_write_failure(result.outcome)
        created = NdtDeliverableVersionResponse.model_validate(self._success_json(result.response_json))
        return await self.get_deliverable_version(deliverable_id, created.version_id)

    async def get_deliverable_version(self, deliverable_id: str, version_id: str | int) -> NdtDeliverableVersionResponse:
        """Fetch an immutable version by its ID or its number within this deliverable."""
        row = await self._deliverable_head_or_raise(deliverable_id)
        version = await self._repository.get_deliverable_version(
            self._owner_user_id,
            row.project_id,
            deliverable_id,
            version_id,
        )
        if version is None:
            raise NdtNotFoundError("NDT deliverable version not found.")
        return await self._version_with_lineage(version)

    async def get_current_deliverable_version(self, deliverable_id: str) -> NdtDeliverableVersionResponse:
        row = await self._deliverable_head_or_raise(deliverable_id)
        if not row.current_version_id:
            raise NdtNotFoundError("NDT deliverable has no current version.")
        version = await self._repository.get_deliverable_version(self._owner_user_id, row.project_id, deliverable_id, row.current_version_id)
        if version is None:
            raise NdtNotFoundError("NDT deliverable version not found.")
        return await self._version_with_lineage(version)

    async def _version_with_lineage(self, version: NdtDeliverableVersionRow) -> NdtDeliverableVersionResponse:
        owner, project_id, version_id = self._owner_user_id, version.project_id, version.deliverable_version_id
        result_ids = await self._repository.get_version_result_ids(owner, project_id, version_id)
        published_ids = await self._repository.get_version_published_result_ids(owner, project_id, version_id)
        source_plan = await self._repository.get_version_source_plan_id(owner, project_id, version_id)
        evidence = await self._repository.get_version_evidence_refs(owner, project_id, version_id)
        analysis_lineage = await self._repository.get_version_analysis_lineage(owner, project_id, version_id)
        published_lineage = await self._repository.get_version_published_lineage(owner, project_id, version_id)
        reasons = await self._repository.get_version_revalidation_reasons(owner, project_id, version, source_plan, analysis_lineage, published_lineage)
        if evidence:
            reasons.extend(await asyncio.to_thread(self._evidence_revalidation_reasons, evidence))
        if template := version.project_facts_snapshot_json.get("template"):
            from app.ndt.kb.library import LibraryService
            try:
                reference = LibraryReference.model_validate(template["reference"])
                await asyncio.to_thread(LibraryService(owner, reference.scope).read, reference, purpose="display")
            except (KeyError, OSError, ValueError, PermissionError, sqlite3.Error):
                reasons.append("template_unavailable")
        return self._version_response(version, result_ids, published_ids, source_plan, [ref.evidence_ref_id for ref in evidence], analysis_lineage, published_lineage, list(dict.fromkeys(reasons)))

    def _evidence_revalidation_reasons(self, evidence: list[NdtEvidenceRefRow]) -> list[str]:
        from app.ndt.kb.corpus_retrieval import _generation
        from app.ndt.kb.corpus_store import CorpusLibrary
        from app.ndt.kb.corpus_versions import version_state
        from app.ndt.kb.schemas import LibraryReference
        from app.ndt.kb.service import StandardsService

        reasons = []
        for ref in evidence:
            try:
                reference = ref.snapshot_json["reference"]
                if reference.get("schema_version") == "ndt-library-v2":
                    from app.ndt.kb.corpus_retrieval import is_corpus_reference
                    from app.ndt.kb.corpus_versions import select_corpus
                    from app.ndt.kb.library import LibraryService
                    from app.ndt.kb.schemas import LibraryReference
                    library = LibraryService(self._owner_user_id, reference["scope"])
                    resolved = LibraryReference.model_validate(reference)
                    current = library.read(resolved, purpose="external_model")
                    if current["current_status"] != ref.snapshot_json.get("current_status"):
                        reasons.append("standard_status_changed:" + ref.evidence_ref_id)
                    if is_corpus_reference(resolved):
                        selected = select_corpus(library.root)
                        active_changed = selected is None or selected["digest"] != resolved.revision
                    else:
                        active_changed = library.store.state()["active"] != ref.index_generation
                    if active_changed:
                        reasons.append("standard_index_changed:" + ref.evidence_ref_id)
                    continue
                previous_status = ref.snapshot_json["current_status"]
                if reference.get("schema_version") == "ndt-library-v2":
                    corpus = CorpusLibrary(self._owner_user_id)
                    result = corpus.read(LibraryReference.model_validate(reference), purpose="external_model")
                    current_status = result["current_status"]
                    digest = version_state(corpus)["active_digest"]
                    generation = _generation(digest) if digest else None
                else:
                    document_status = ref.snapshot_json["document_status"]
                    service = StandardsService(owner=self._owner_user_id, scope=ref.scope)
                    current_status = service.current_status({"standard_id": reference["standard_id"], **document_status})
                    generation = service.store.state()["active"]
                if current_status != previous_status:
                    reasons.append("standard_status_changed:" + ref.evidence_ref_id)
                if generation != ref.index_generation:
                    reasons.append("standard_index_changed:" + ref.evidence_ref_id)
            except (KeyError, OSError, ValueError, PermissionError, sqlite3.Error):
                reasons.append("standard_evidence_unavailable:" + ref.evidence_ref_id)
        return reasons

    def _ensure_project_identity(self, project_id: str, name: str, project_type: NdtProjectType) -> ProjectResponse:
        try:
            project = self._project_store.get_owned(project_id)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            return self._project_store.create_owned(
                name=name,
                project_id=project_id,
                project_type=project_type,
                metadata={},
            )
        if project.type != project_type or project.name != name.strip() or project.metadata:
            raise NdtConflictError("Project ID is already used by another project identity.")
        return project

    def _project_response(self, profile: NdtProjectProfileRow, project: ProjectResponse) -> NdtProjectResponse:
        if project.type not in NDT_PROJECT_TYPES or profile.project_type != project.type or profile.status != "draft":
            raise NdtNotFoundError("NDT project not found.")
        return NdtProjectResponse(
            project_id=project.project_id,
            name=project.name,
            type=project.type,
            status="draft",
            metadata=profile.metadata_json,
            version=profile.revision,
            created_at=_iso(profile.created_at),
            updated_at=_iso(profile.updated_at),
        )

    async def _deliverable_response(self, row: NdtDeliverableRow) -> NdtDeliverableResponse:
        version = await self._repository.get_current_deliverable_version(self._owner_user_id, row.project_id, row)
        if version is None:
            raise NdtNotFoundError("NDT deliverable not found.")
        return self._deliverable_response_from_version(row, version)

    @staticmethod
    def _deliverable_response_from_version(
        row: NdtDeliverableRow,
        version: NdtDeliverableVersionRow,
    ) -> NdtDeliverableResponse:
        if row.status != "draft" or row.deliverable_type not in {"plan", "report"}:
            raise NdtNotFoundError("NDT deliverable not found.")
        return NdtDeliverableResponse(
            deliverable_id=row.deliverable_id,
            project_id=row.project_id,
            kind=row.deliverable_type,
            status="draft",
            title=row.title,
            content=version.content,
            content_hash=version.content_hash,
            version=row.revision,
            created_at=_iso(row.created_at),
            updated_at=_iso(row.updated_at),
        )

    @staticmethod
    def _version_response(
        row: NdtDeliverableVersionRow,
        analysis_result_ids: list[str],
        published_result_ids: list[str],
        source_plan_version_id: str | None,
        evidence_ref_ids: list[str],
        analysis_lineage: list[dict] | None = None,
        published_result_lineage: list[dict] | None = None,
        revalidation_reasons: list[str] | None = None,
    ) -> NdtDeliverableVersionResponse:
        preview = row.project_facts_snapshot_json.get("report_preview", {})
        return NdtDeliverableVersionResponse(
            version_id=row.deliverable_version_id,
            deliverable_id=row.deliverable_id,
            project_id=row.project_id,
            version=row.version_number,
            content=row.content,
            content_hash=row.content_hash,
            analysis_result_ids=analysis_result_ids,
            published_result_ids=published_result_ids,
            demo_result_ids=preview.get("demo_result_ids", []),
            based_on_version_id=preview.get("based_on_version_id"),
            source_plan_version_id=source_plan_version_id,
            evidence_ref_ids=evidence_ref_ids,
            project_facts_snapshot=row.project_facts_snapshot_json,
            template_reference=row.project_facts_snapshot_json.get("template", {}).get("reference"),
            analysis_lineage=analysis_lineage or [],
            published_result_lineage=published_result_lineage or [],
            revalidation_reasons=revalidation_reasons or [],
            created_at=_iso(row.created_at),
        )

    async def _deliverable_head_or_raise(self, deliverable_id: str) -> NdtDeliverableRow:
        if await self._deleted("deliverable", deliverable_id):
            raise NdtNotFoundError("NDT deliverable deleted.")
        row = await self._repository.get_deliverable_by_id(self._owner_user_id, deliverable_id)
        if row is None:
            raise NdtNotFoundError("NDT deliverable not found.")
        await self.get_project(row.project_id)
        return row

    @staticmethod
    def _success_json(response_json: dict | None) -> dict:
        if not isinstance(response_json, dict):
            raise NdtRepositoryError("Idempotent write has no replay response.")
        return response_json

    @staticmethod
    def _raise_project_write_failure(outcome: str) -> None:
        if outcome == "not_found":
            raise NdtNotFoundError("NDT project not found.")
        if outcome == "conflict":
            raise NdtConflictError("NDT project has changed; reload before editing.")

    @staticmethod
    def _raise_deliverable_write_failure(outcome: str) -> None:
        if outcome == "not_found":
            raise NdtNotFoundError("NDT deliverable not found.")
        if outcome == "conflict":
            raise NdtConflictError("NDT deliverable has changed; reload before editing.")


async def assert_legacy_project_mutation_allowed(owner_user_id: str, project_id: str) -> None:
    """Reject generic mutation of a Project controlled by the NDT service."""

    session_factory = get_session_factory()
    if session_factory is None:
        return
    if await NdtRepository(session_factory).has_project_profile(owner_user_id, project_id):
        raise NdtConflictError("NDT projects require the versioned NDT update workflow.")


__all__ = [
    "NdtConflictError",
    "NdtIdempotencyConflict",
    "NdtNotFoundError",
    "NdtProjectService",
    "NdtRepositoryError",
    "assert_legacy_project_mutation_allowed",
]
