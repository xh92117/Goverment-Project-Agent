"""NDT domain operations shared by the HTTP facade and later agent tools.

The service is intentionally unaware of FastAPI routes. It receives a
server-derived owner and the shared Project store, then keeps NDT authority in
the application database rather than legacy generic Project metadata.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from app.gateway.project_store import ProjectResponse, ProjectStore
from app.ndt.deliverables import GATES, candidate_markdown
from app.ndt.models import NdtDeletedResourceRow, NdtDeliverableRow, NdtDeliverableVersionRow, NdtProjectProfileRow, NdtPublishedAnalysisResultRow
from app.ndt.repositories import NdtIdempotencyConflict, NdtRepository, NdtRepositoryError
from app.ndt.schemas import (
    NDT_PROJECT_TYPE,
    NdtDeliverableCreateRequest,
    NdtDeliverablePatchRequest,
    NdtDeliverableResponse,
    NdtDeliverableVersionResponse,
    NdtProjectCreateRequest,
    NdtProjectMetadata,
    NdtProjectPatchRequest,
    NdtProjectResponse,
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
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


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

        project = self._ensure_project_identity(project_id, body.name)
        result = await self._repository.finalize_project_create_intent(
            self._owner_user_id,
            operation,
            idempotency_key,
            request_hash=request_hash,
            project_id=project_id,
            project_type=NDT_PROJECT_TYPE,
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

    async def list_deliverables(self, project_id: str) -> list[NdtDeliverableResponse]:
        await self.get_project(project_id)
        rows = await self._repository.list_deliverables(self._owner_user_id, project_id)
        return [await self._deliverable_response(row) for row in rows if not await self._deleted("deliverable", row.deliverable_id)]

    async def list_published_results(self, project_id: str) -> list[NdtPublishedAnalysisResultResponse]:
        await self.get_project(project_id)
        rows = await self._repository.list_published_analysis_results(self._owner_user_id, project_id)
        return [published_result_response(row) for row in rows]

    async def create_candidate(self, project_id: str, kind: str, *, idempotency_key: str) -> NdtDeliverableResponse:
        body = NdtDeliverableCreateRequest(kind=kind, title="无损检测方案候选稿" if kind == "plan" else "无损检测报告候选稿", content=candidate_markdown(kind))
        return await self.create_deliverable(project_id, body, idempotency_key=idempotency_key)

    async def export_draft_markdown(self, deliverable_id: str, version_id: str) -> str:
        version = await self.get_deliverable_version(deliverable_id, version_id)
        if hashlib.sha256(version.content.encode("utf-8")).hexdigest() != version.content_hash:
            raise NdtConflictError("Draft content integrity check failed.")
        # No source resolver is invoked: free text cannot acquire authoritative
        # evidence/result semantics or permission to read local image paths.
        markdown = f"# NDT 草稿导出\n\n仅为草稿，不作为工程结论。正文及其中的签署文字均为未验证草稿。\n\n版本 ID：{version.version_id}\n\n内容 SHA256\n\n{version.content_hash}\n\n" + "\n\n".join(GATES) + "\n\n" + version.content
        if version.analysis_result_ids:
            markdown += "\n\n## 关联分析原始结果（未经工程验证）\n\n以下字段是厂商原始输出，单位、舍入及工程判据尚未确认；正文中的数字不会因此自动获得权威性。"
            for result_id in version.analysis_result_ids:
                result = await self._repository.get_accepted_result_by_id(self._owner_user_id, version.project_id, result_id)
                if result is None:
                    raise NdtConflictError("Linked analysis result is no longer available.")
                markdown += (
                    f"\n\n- 结果 ID：{result.result_id}；分析 ID：{result.analysis_id}；原始输出 SHA256：{result.output_sha256}"
                    f"；Recipe：{result.recipe_version}；Adapter：{result.adapter_version}"
                    f"；原件 SHA256：{result.provenance_json.get('raw_sha256', '未记录')}"
                    f"\n\n```json\n{json.dumps(result.metrics_json, ensure_ascii=False, sort_keys=True)}\n```"
                )
        if version.published_result_ids:
            markdown += "\n\n## 已确认并发布的检测结果\n\n以下结果由用户从数据分析中心确认后发布到本项目。"
            for published_result_id in version.published_result_ids:
                published = await self._repository.get_published_analysis_result(self._owner_user_id, version.project_id, published_result_id)
                if published is None:
                    raise NdtConflictError("Imported published result is no longer available.")
                snapshot = published.snapshot_json
                markdown += (
                    f"\n\n### {published.title}"
                    f"\n\n- 发布结果 ID：{published.published_result_id}；来源分析 ID：{published.source_analysis_id}"
                    f"；原始结果 SHA256：{published.source_result_hash}；Adapter：{snapshot.get('adapter_version', '未记录')}"
                    f"\n\n```json\n{json.dumps(snapshot.get('vendor_result', {}), ensure_ascii=False, sort_keys=True)}\n```"
                )
        return markdown

    async def create_deliverable(
        self,
        project_id: str,
        body: NdtDeliverableCreateRequest,
        *,
        idempotency_key: str,
    ) -> NdtDeliverableResponse:
        await self.get_project(project_id)
        request_hash = _request_hash({"project_id": project_id, **body.model_dump(mode="json")})
        result = await self._repository.create_deliverable_idempotently(
            self._owner_user_id,
            project_id,
            deliverable_type=body.kind,
            title=body.title,
            content=body.content,
            analysis_result_ids=body.analysis_result_ids,
            published_result_ids=body.published_result_ids,
            operation="ndt.deliverable.create",
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            response_json_factory=lambda row, version: self._deliverable_response_from_version(row, version).model_dump(mode="json"),
        )
        return NdtDeliverableResponse.model_validate(self._success_json(result.response_json))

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
    ) -> NdtDeliverableResponse:
        if await self._deleted("deliverable", deliverable_id):
            raise NdtNotFoundError("NDT deliverable deleted.")
        row = await self._repository.get_deliverable_by_id(self._owner_user_id, deliverable_id)
        if row is None:
            raise NdtNotFoundError("NDT deliverable not found.")
        await self.get_project(row.project_id)
        request_hash = _request_hash({"deliverable_id": deliverable_id, **body.model_dump(mode="json")})
        result = await self._repository.update_deliverable_idempotently(
            self._owner_user_id,
            row.project_id,
            deliverable_id,
            expected_revision=body.expected_version,
            title=body.title,
            content=body.content,
            analysis_result_ids=body.analysis_result_ids,
            published_result_ids=body.published_result_ids,
            operation="ndt.deliverable.update",
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            response_json_factory=lambda head, version, _results, _published: self._deliverable_response_from_version(head, version).model_dump(mode="json"),
        )
        self._raise_deliverable_write_failure(result.outcome)
        return NdtDeliverableResponse.model_validate(self._success_json(result.response_json))

    async def list_deliverable_versions(self, deliverable_id: str) -> list[NdtDeliverableVersionResponse]:
        row = await self._deliverable_head_or_raise(deliverable_id)
        versions = await self._repository.list_deliverable_versions(
            self._owner_user_id,
            row.project_id,
            row.deliverable_id,
        )
        return [
            self._version_response(
                version,
                await self._repository.get_version_result_ids(self._owner_user_id, row.project_id, version.deliverable_version_id),
                await self._repository.get_version_published_result_ids(self._owner_user_id, row.project_id, version.deliverable_version_id),
            )
            for version in versions
        ]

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
            response_json_factory=lambda _head, version, results, published: self._version_response(version, results, published).model_dump(mode="json"),
        )
        self._raise_deliverable_write_failure(result.outcome)
        return NdtDeliverableVersionResponse.model_validate(self._success_json(result.response_json))

    async def get_deliverable_version(self, deliverable_id: str, version_id: str) -> NdtDeliverableVersionResponse:
        row = await self._deliverable_head_or_raise(deliverable_id)
        version = await self._repository.get_deliverable_version(
            self._owner_user_id,
            row.project_id,
            deliverable_id,
            version_id,
        )
        if version is None:
            raise NdtNotFoundError("NDT deliverable version not found.")
        return self._version_response(
            version,
            await self._repository.get_version_result_ids(self._owner_user_id, row.project_id, version.deliverable_version_id),
            await self._repository.get_version_published_result_ids(self._owner_user_id, row.project_id, version.deliverable_version_id),
        )

    def _ensure_project_identity(self, project_id: str, name: str) -> ProjectResponse:
        try:
            project = self._project_store.get_owned(project_id)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            return self._project_store.create_owned(
                name=name,
                project_id=project_id,
                project_type=NDT_PROJECT_TYPE,
                metadata={},
            )
        if project.type != NDT_PROJECT_TYPE or project.name != name.strip() or project.metadata:
            raise NdtConflictError("Project ID is already used by another project identity.")
        return project

    def _project_response(self, profile: NdtProjectProfileRow, project: ProjectResponse) -> NdtProjectResponse:
        if project.type != NDT_PROJECT_TYPE or profile.project_type != NDT_PROJECT_TYPE or profile.status != "draft":
            raise NdtNotFoundError("NDT project not found.")
        return NdtProjectResponse(
            project_id=project.project_id,
            name=project.name,
            type=NDT_PROJECT_TYPE,
            status="draft",
            metadata=NdtProjectMetadata.model_validate(profile.metadata_json),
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
    def _version_response(row: NdtDeliverableVersionRow, analysis_result_ids: list[str], published_result_ids: list[str]) -> NdtDeliverableVersionResponse:
        return NdtDeliverableVersionResponse(
            version_id=row.deliverable_version_id,
            deliverable_id=row.deliverable_id,
            project_id=row.project_id,
            version=row.version_number,
            content=row.content,
            content_hash=row.content_hash,
            analysis_result_ids=analysis_result_ids,
            published_result_ids=published_result_ids,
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
