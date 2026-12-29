"""Application-owned repositories for NDT metadata.

Every lookup accepts the server-derived owner explicitly.  There is no
``None`` or client-supplied-owner escape hatch: a resource that belongs to a
different account is indistinguishable from a missing resource to callers.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, TypeVar
from uuid import uuid4

from sqlalchemy import case, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ndt.document_previews import mark_preview_saved, preview_query
from app.ndt.models import (
    NdtAnalysisAttemptRow,
    NdtAnalysisRequestRow,
    NdtAnalysisResultRow,
    NdtArtifactRow,
    NdtDatasetRow,
    NdtDatasetVersionRow,
    NdtDeletedResourceRow,
    NdtDeliverableRow,
    NdtDeliverableVersionAnalysisResultRow,
    NdtDeliverableVersionEvidenceRefRow,
    NdtDeliverableVersionPlanRow,
    NdtDeliverableVersionPublishedResultRow,
    NdtDeliverableVersionRow,
    NdtEvidenceRefRow,
    NdtIdempotencyRecordRow,
    NdtProjectProfileRow,
    NdtPublishedAnalysisResultRow,
)
from app.ndt.reports import activity_grounding_feedback, observation_texts, report_body_issues, report_wording_feedback, table_grounding_feedback, unsupported_activity_claims, unsupported_table_rows
from app.ndt.schemas import NdtProjectRegistration, project_registered_inputs
from app.ndt.software_adapters import adapter_for_recipe

T = TypeVar("T")


class NdtRepositoryError(RuntimeError):
    """A repository constraint or input violation safe to expose as a 4xx."""


class NdtIdempotencyConflict(NdtRepositoryError):
    """The same owner/operation/key was reused with another request body."""


class NdtNativeMethodConflict(NdtRepositoryError):
    """The selected native recipe conflicts with a confirmed project method."""


class NdtProjectSpecimensChanged(NdtRepositoryError):
    def __init__(self):
        super().__init__("本次任务绑定的试件登记已变化。请重新确认项目范围后发起任务。")


async def _preview_for_write(session, owner, project, scope, *, kind, content, deliverable_id=None, current=None):
    if scope is None:
        return None
    preview = await session.scalar(preview_query(owner, project, *scope))
    if (preview is None or kind != "report" or preview.saved_json is not None
            or preview.content_hash != content_hash(content)):
        raise NdtRepositoryError("Report preview changed, was already saved, or is unavailable.")
    if deliverable_id is not None:
        base = preview.references_json.get("base_report") or {}
        if (base.get("deliverable_id") != deliverable_id or base.get("version_id") != current.deliverable_version_id
                or base.get("content_hash") != current.content_hash):
            raise NdtRepositoryError("The original report has changed. Generate a new preview from its current version.")
    if demo_ids := preview.references_json.get("demo_result_ids"):
        from app.ndt.demo_results import demo_report_table_present
        from app.ndt.models import NdtDemoResultRow

        rows = list(await session.scalars(select(NdtDemoResultRow).where(
            NdtDemoResultRow.owner_user_id == owner, NdtDemoResultRow.project_id == project,
            NdtDemoResultRow.result_id.in_(demo_ids),
        )))
        if len(rows) != len(demo_ids) or any(
                (row.source_plan_version_id is not None and row.source_plan_version_id != preview.references_json.get("source_plan_version_id"))
                or not demo_report_table_present(content, row.snapshot) for row in rows):
            raise NdtRepositoryError("The demonstration results are unavailable or cite different plan versions.")
    return preview


def _snapshot_preview(version, preview, *, previous=None):
    if preview is not None:
        base = preview.references_json.get("base_report") or {}
        data = {"preview_id": preview.preview_id, "based_on_version_id": base.get("version_id"),
                "demo_result_ids": preview.references_json.get("demo_result_ids", [])}
        if "template_source" in preview.references_json:
            data["template_source"] = preview.references_json["template_source"]
    elif previous is not None and previous.content_hash == version.content_hash:
        data = previous.project_facts_snapshot_json.get("report_preview")
    else:
        data = None
    if data:
        version.project_facts_snapshot_json = {**version.project_facts_snapshot_json, "report_preview": data}


class NdtInvalidResultReference(NdtRepositoryError):
    """Result references rejected before draft writes, after confirmed rollback."""

    def __init__(self, field: str) -> None:
        self.field = field
        source = "accepted result.result_id" if field == "analysis_result_ids" else "published_results.published_result_id"
        super().__init__(f"{field} must contain unique {source} values in the current project. "
                         "Analysis IDs, accepted result IDs and published result IDs are not interchangeable.")


class NdtReportValidationError(NdtRepositoryError):
    """An agent report was rejected before mutation and its claim rolled back."""

    def __init__(self, issues: list[str], *, wording_feedback: dict | None = None, grounding_feedback: dict | None = None) -> None:
        self.issues = issues
        self.wording_feedback = wording_feedback
        self.grounding_feedback = grounding_feedback
        super().__init__("Report not saved. Cite results published to this project and remove internal fields/identifiers, implementation terms and tool-process narration from the body and title. Preserve verified facts and limitations. "
                         "Do not publish automatically or substitute raw analysis references; an unpublished template may be returned without saving.")


@dataclass(frozen=True)
class IdempotentWriteResult[T]:
    outcome: Literal["created", "updated", "replayed", "conflict", "not_found"]
    row: T | None = None
    deliverable_version: NdtDeliverableVersionRow | None = None
    response_json: dict | None = None


@dataclass(frozen=True)
class IdempotencyClaim:
    record: NdtIdempotencyRecordRow
    claimed: bool


def _utcnow() -> datetime:
    return datetime.now(UTC)


def content_hash(content: str) -> str:
    """Return a stable SHA-256 hex digest for an immutable draft snapshot."""

    return hashlib.sha256(content.encode("utf-8")).hexdigest()


class NdtRepository:
    """Short-session SQL repository for NDT application tables."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    @staticmethod
    async def _validate_native_project_method(
        session: AsyncSession, owner: str, project: str, recipe_id: str | None, recipe_version: str | None = None,
        method_conflicts: dict[str, str] | None = None,
    ) -> None:
        adapter = adapter_for_recipe(recipe_id, recipe_version) if recipe_id is not None else None
        if adapter is None and method_conflicts is None:
            return
        metadata = await session.scalar(select(NdtProjectProfileRow.metadata_json).where(
            NdtProjectProfileRow.owner_user_id == owner,
            NdtProjectProfileRow.project_id == project,
        ).with_for_update())
        if metadata is None:
            raise NdtRepositoryError("Project is unavailable.")
        if metadata.get("schema_version") == "1.1.0":
            registration = NdtProjectRegistration.model_validate(metadata)
            message = method_conflicts.get(registration.method) if method_conflicts is not None else adapter.project_method_conflict(registration.method)
            if message:
                raise NdtNativeMethodConflict(message)

    @staticmethod
    async def _project_facts_snapshot(session: AsyncSession, owner: str, project: str, *,
                                      expected_registered_specimens: tuple[str, ...] | None = None) -> dict:
        query = select(NdtProjectProfileRow).where(
            NdtProjectProfileRow.owner_user_id == owner,
            NdtProjectProfileRow.project_id == project,
        )
        if expected_registered_specimens is not None:
            # PostgreSQL locks the project row; SQLite already holds the writer
            # lock acquired by the idempotency claim before this snapshot.
            query = query.with_for_update()
        profile = await session.scalar(query)
        if profile is None:
            raise NdtRepositoryError("Project is unavailable.")
        snapshot = {"project_id": project, "project_revision": profile.revision, "metadata": profile.metadata_json}
        if profile.metadata_json.get("schema_version") == "1.1.0":
            snapshot["registered_inputs"] = project_registered_inputs(NdtProjectRegistration.model_validate(profile.metadata_json))
        if expected_registered_specimens is not None:
            values = snapshot.get("registered_inputs", {}).get("specimen_ids", {}).get("values")
            if not values or set(values) != set(expected_registered_specimens):
                raise NdtProjectSpecimensChanged()
        return snapshot

    @staticmethod
    async def _version_plan_id(session: AsyncSession, owner: str, project: str, version_id: str) -> str | None:
        return await session.scalar(select(NdtDeliverableVersionPlanRow.source_plan_version_id).where(
            NdtDeliverableVersionPlanRow.owner_user_id == owner,
            NdtDeliverableVersionPlanRow.project_id == project,
            NdtDeliverableVersionPlanRow.deliverable_version_id == version_id,
        ))

    @staticmethod
    async def _attach_version_plan(session: AsyncSession, owner: str, project: str, version_id: str, source_plan_version_id: str | None) -> None:
        if source_plan_version_id is None:
            return
        source = await session.scalar(select(NdtDeliverableVersionRow).where(
            NdtDeliverableVersionRow.owner_user_id == owner,
            NdtDeliverableVersionRow.project_id == project,
            NdtDeliverableVersionRow.deliverable_version_id == source_plan_version_id,
        ))
        if source is None:
            raise NdtRepositoryError("Source plan version is not available in this project.")
        head = await session.scalar(select(NdtDeliverableRow).where(
            NdtDeliverableRow.owner_user_id == owner,
            NdtDeliverableRow.project_id == project,
            NdtDeliverableRow.deliverable_id == source.deliverable_id,
            NdtDeliverableRow.deliverable_type == "plan",
        ))
        if head is None:
            raise NdtRepositoryError("Source version is not a plan.")
        deleted = await session.scalar(select(NdtDeletedResourceRow.resource_id).where(
            NdtDeletedResourceRow.owner_user_id == owner,
            NdtDeletedResourceRow.kind == "deliverable",
            NdtDeletedResourceRow.resource_id == head.deliverable_id,
        ))
        if deleted is not None:
            raise NdtRepositoryError("Source plan is deleted.")
        session.add(NdtDeliverableVersionPlanRow(
            owner_user_id=owner,
            project_id=project,
            deliverable_version_id=version_id,
            source_plan_version_id=source_plan_version_id,
        ))

    @staticmethod
    async def _result_plan_version(session: AsyncSession, owner: str, project: str, result_ids: list[str], report_plan_version_id: str | None) -> str | None:
        linked = set()
        for result_id in result_ids:
            result = await session.scalar(select(NdtAnalysisResultRow).where(
                NdtAnalysisResultRow.owner_user_id == owner,
                NdtAnalysisResultRow.project_id == project,
                NdtAnalysisResultRow.result_id == result_id,
                NdtAnalysisResultRow.accepted_at.is_not(None),
            ))
            if result is None:
                raise NdtRepositoryError("Analysis result is not accepted in this project.")
            source = result.provenance_json.get("request", {}).get("source_plan_version_id")
            if source:
                linked.add(source)
        if len(linked) > 1 or (report_plan_version_id is not None and linked and linked != {report_plan_version_id}):
            raise NdtRepositoryError("Report plan version does not match its analysis results.")
        return report_plan_version_id or next(iter(linked), None)

    @staticmethod
    async def _version_evidence_ref_ids(session: AsyncSession, owner: str, project: str, version_id: str) -> list[str]:
        rows = await session.scalars(select(NdtDeliverableVersionEvidenceRefRow.evidence_ref_id).where(
            NdtDeliverableVersionEvidenceRefRow.owner_user_id == owner,
            NdtDeliverableVersionEvidenceRefRow.project_id == project,
            NdtDeliverableVersionEvidenceRefRow.deliverable_version_id == version_id,
        ).order_by(NdtDeliverableVersionEvidenceRefRow.ordinal))
        return list(rows)

    @staticmethod
    async def _attach_version_evidence_refs(session: AsyncSession, owner: str, project: str, version_id: str, evidence_ref_ids: list[str]) -> None:
        if len(evidence_ref_ids) != len(set(evidence_ref_ids)):
            raise NdtRepositoryError("Duplicate evidence references are not allowed.")
        for ordinal, evidence_ref_id in enumerate(evidence_ref_ids):
            exists = await session.scalar(select(NdtEvidenceRefRow.evidence_ref_id).where(
                NdtEvidenceRefRow.owner_user_id == owner,
                NdtEvidenceRefRow.project_id == project,
                NdtEvidenceRefRow.evidence_ref_id == evidence_ref_id,
            ))
            if exists is None:
                raise NdtRepositoryError("Evidence reference is not available in this project.")
            session.add(NdtDeliverableVersionEvidenceRefRow(
                owner_user_id=owner,
                project_id=project,
                deliverable_version_id=version_id,
                evidence_ref_id=evidence_ref_id,
                ordinal=ordinal,
            ))

    @staticmethod
    async def _version_result_ids(session: AsyncSession, owner: str, project: str, version_id: str) -> list[str]:
        rows = await session.scalars(
            select(NdtDeliverableVersionAnalysisResultRow.result_id)
            .where(
                NdtDeliverableVersionAnalysisResultRow.owner_user_id == owner,
                NdtDeliverableVersionAnalysisResultRow.project_id == project,
                NdtDeliverableVersionAnalysisResultRow.deliverable_version_id == version_id,
            )
            .order_by(NdtDeliverableVersionAnalysisResultRow.ordinal)
        )
        return list(rows)

    @staticmethod
    async def _validate_result_references(session: AsyncSession, owner: str, project: str, result_ids: list[str], published_result_ids: list[str]) -> None:
        """Validate both namespaces in the write transaction before adding a draft/version."""
        for field, ids, model, column in (
            ("analysis_result_ids", result_ids, NdtAnalysisResultRow, NdtAnalysisResultRow.result_id),
            ("published_result_ids", published_result_ids, NdtPublishedAnalysisResultRow, NdtPublishedAnalysisResultRow.published_result_id),
        ):
            if not ids:
                continue
            statement = select(column).where(model.owner_user_id == owner, model.project_id == project, column.in_(ids))
            if model is NdtAnalysisResultRow:
                statement = statement.where(model.accepted_at.is_not(None))
            found = set(await session.scalars(statement))
            if len(set(ids)) != len(ids) or found != set(ids):
                # The idempotency claim is also rolled back. A failed rollback must
                # propagate as an unknown effect, never as this safe input error.
                await session.rollback()
                raise NdtInvalidResultReference(field)

    @staticmethod
    async def _validate_agent_report(session, owner, project, *, content, title, result_ids, published_result_ids, deliverable_id=None):
        published = list(await session.scalars(select(NdtPublishedAnalysisResultRow).where(
            NdtPublishedAnalysisResultRow.owner_user_id == owner, NdtPublishedAnalysisResultRow.project_id == project,
            NdtPublishedAnalysisResultRow.published_result_id.in_(published_result_ids))))
        issues = []
        if not published_result_ids:
            issues.append("report_publication_required")
        if not set(result_ids) <= {row.source_result_id for row in published}:
            issues.append("unpublished_analysis_in_report")
        values = [project, deliverable_id, *result_ids, *published_result_ids]
        values.extend(value for row in published for value in (row.source_project_id, row.source_analysis_id, row.source_result_id, row.source_result_hash))
        for row in published:
            provenance = row.snapshot_json.get("provenance")
            request = provenance.get("request") if isinstance(provenance, dict) else None
            if isinstance(request, dict):
                values.extend(request.get(key) for key in ("dataset_id", "raw_sha256", "source_plan_version_id"))
        issues.extend(report_body_issues(title + "\n" + content, values))
        observations = [text for row in published for text in observation_texts(row.snapshot_json.get("vendor_result", {}))]
        unsupported = unsupported_activity_claims(title + "\n" + content, observations)
        if unsupported:
            issues.append("unsupported_activity_claim")
        table_lines = unsupported_table_rows(content, [row.snapshot_json.get("vendor_result", {}) for row in published])
        grounding = activity_grounding_feedback(unsupported) if unsupported else None
        if table_lines:
            issues.append("unsupported_table_detail")
            table_feedback = table_grounding_feedback(table_lines)
            grounding = {**(grounding or {}), **table_feedback,
                "instruction": ((grounding["instruction"] + " ") if grounding else "") + table_feedback["instruction"]}
        if issues:
            await session.rollback()
            raise NdtReportValidationError(issues, wording_feedback=(
                report_wording_feedback(content, title=title) if "implementation_details_in_body" in issues else None),
                grounding_feedback=grounding)

    @staticmethod
    async def _attach_version_results(session: AsyncSession, owner: str, project: str, version_id: str, result_ids: list[str]) -> None:
        # Both write entry points validate the full reference set before mutation.
        for ordinal, result_id in enumerate(result_ids):
            session.add(NdtDeliverableVersionAnalysisResultRow(
                owner_user_id=owner,
                project_id=project,
                deliverable_version_id=version_id,
                result_id=result_id,
                ordinal=ordinal,
            ))

    async def preflight_report(self, owner, project, *, content, title, result_ids, published_result_ids, deliverable_id=None):
        """Read-only early check; the actual write transaction must repeat it."""
        async with self._sf() as session:
            await self._validate_result_references(session, owner, project, result_ids, published_result_ids)
            await self._validate_agent_report(session, owner, project, content=content, title=title,
                result_ids=result_ids, published_result_ids=published_result_ids, deliverable_id=deliverable_id)

    @staticmethod
    async def _version_published_result_ids(session: AsyncSession, owner: str, project: str, version_id: str) -> list[str]:
        rows = await session.scalars(
            select(NdtDeliverableVersionPublishedResultRow.published_result_id)
            .where(
                NdtDeliverableVersionPublishedResultRow.owner_user_id == owner,
                NdtDeliverableVersionPublishedResultRow.project_id == project,
                NdtDeliverableVersionPublishedResultRow.deliverable_version_id == version_id,
            )
            .order_by(NdtDeliverableVersionPublishedResultRow.ordinal)
        )
        return list(rows)

    @staticmethod
    async def _attach_version_published_results(session: AsyncSession, owner: str, project: str, version_id: str, published_result_ids: list[str]) -> None:
        for ordinal, published_result_id in enumerate(published_result_ids):
            session.add(
                NdtDeliverableVersionPublishedResultRow(
                    owner_user_id=owner,
                    project_id=project,
                    deliverable_version_id=version_id,
                    published_result_id=published_result_id,
                    ordinal=ordinal,
                )
            )

    @staticmethod
    async def _claim_in_session(
        session: AsyncSession,
        *,
        owner_user_id: str,
        operation: str,
        idempotency_key: str,
        request_hash: str,
        resource_kind: str | None = None,
        resource_id: str | None = None,
        resource_revision: int | None = None,
    ) -> IdempotencyClaim:
        identity = (owner_user_id, operation, idempotency_key)
        existing = await session.get(NdtIdempotencyRecordRow, identity, with_for_update=True)
        if existing is not None:
            if existing.request_hash != request_hash:
                raise NdtIdempotencyConflict("Idempotency-Key was reused with another request.")
            return IdempotencyClaim(existing, claimed=False)

        record = NdtIdempotencyRecordRow(
            owner_user_id=owner_user_id,
            operation=operation,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            state="pending",
            resource_kind=resource_kind,
            resource_id=resource_id,
            resource_revision=resource_revision,
        )
        try:
            session.add(record)
            await session.flush()
        except IntegrityError:
            await session.rollback()
            existing = await session.get(NdtIdempotencyRecordRow, identity, with_for_update=True)
            if existing is None:
                raise NdtRepositoryError("Could not claim idempotency key.")
            if existing.request_hash != request_hash:
                raise NdtIdempotencyConflict("Idempotency-Key was reused with another request.")
            return IdempotencyClaim(existing, claimed=False)
        return IdempotencyClaim(record, claimed=True)

    @staticmethod
    def _complete_in_session(
        record: NdtIdempotencyRecordRow,
        *,
        resource_kind: str,
        resource_id: str,
        resource_revision: int,
        response_json: dict,
    ) -> None:
        record.state = "completed"
        record.resource_kind = resource_kind
        record.resource_id = resource_id
        record.resource_revision = resource_revision
        record.response_json = response_json
        record.updated_at = _utcnow()

    async def create_project_profile(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        project_type: str,
        metadata_schema_version: str,
        metadata_json: dict | None = None,
        status: str = "draft",
    ) -> NdtProjectProfileRow:
        row = NdtProjectProfileRow(
            owner_user_id=owner_user_id,
            project_id=project_id,
            project_type=project_type,
            metadata_schema_version=metadata_schema_version,
            metadata_json=metadata_json or {},
            status=status,
        )
        async with self._sf() as session:
            session.add(row)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise NdtRepositoryError("NDT project already exists.") from exc
            await session.refresh(row)
            return row

    async def get_project_profile(self, owner_user_id: str, project_id: str) -> NdtProjectProfileRow | None:
        stmt = select(NdtProjectProfileRow).where(
            NdtProjectProfileRow.owner_user_id == owner_user_id,
            NdtProjectProfileRow.project_id == project_id,
        )
        async with self._sf() as session:
            return (await session.execute(stmt)).scalar_one_or_none()

    async def list_project_profiles(self, owner_user_id: str) -> list[NdtProjectProfileRow]:
        stmt = select(NdtProjectProfileRow).where(NdtProjectProfileRow.owner_user_id == owner_user_id).order_by(NdtProjectProfileRow.updated_at.desc(), NdtProjectProfileRow.created_at.desc())
        async with self._sf() as session:
            return list((await session.execute(stmt)).scalars())

    async def update_project_profile_idempotently(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        expected_revision: int,
        metadata_json: dict | None,
        operation: str,
        idempotency_key: str,
        request_hash: str,
        apply_legacy_project: Callable[[], object],
        response_json_factory: Callable[[NdtProjectProfileRow, object], dict],
    ) -> IdempotentWriteResult[NdtProjectProfileRow]:
        """Serialize one project revision with its legacy identity-file update.

        The no-op revision write acquires a database writer lock before the
        filesystem callback.  If that callback succeeds but the transaction is
        interrupted, retrying the same expected revision safely writes the
        same name again and then commits the profile plus replay record.
        """

        async with self._sf() as session:
            claim = await self._claim_in_session(
                session,
                owner_user_id=owner_user_id,
                operation=operation,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
            )
            if not claim.claimed:
                if claim.record.state == "completed" and isinstance(claim.record.response_json, dict):
                    return IdempotentWriteResult("replayed", response_json=claim.record.response_json)
                raise NdtRepositoryError("A matching request is still being recovered.")

            lock = await session.execute(
                update(NdtProjectProfileRow)
                .where(
                    NdtProjectProfileRow.owner_user_id == owner_user_id,
                    NdtProjectProfileRow.project_id == project_id,
                    NdtProjectProfileRow.revision == expected_revision,
                )
                .values(revision=NdtProjectProfileRow.revision)
            )
            if lock.rowcount != 1:
                exists = await session.scalar(
                    select(NdtProjectProfileRow.owner_user_id).where(
                        NdtProjectProfileRow.owner_user_id == owner_user_id,
                        NdtProjectProfileRow.project_id == project_id,
                    )
                )
                await session.rollback()
                return IdempotentWriteResult("conflict" if exists else "not_found")

            profile = await session.get(NdtProjectProfileRow, (owner_user_id, project_id))
            if profile is None:
                await session.rollback()
                return IdempotentWriteResult("not_found")
            if metadata_json is not None and profile.metadata_schema_version == "1.1.0" and metadata_json["schema_version"] == "1.0.0":
                raise NdtRepositoryError("Project metadata already uses the explicit registration schema.")
            legacy_project = apply_legacy_project()
            if metadata_json is not None:
                profile.metadata_json = metadata_json
                profile.metadata_schema_version = metadata_json["schema_version"]
            profile.revision = expected_revision + 1
            profile.updated_at = _utcnow()
            await session.flush()
            response_json = response_json_factory(profile, legacy_project)
            self._complete_in_session(
                claim.record,
                resource_kind="project",
                resource_id=project_id,
                resource_revision=profile.revision,
                response_json=response_json,
            )
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise NdtRepositoryError("NDT project could not be updated.") from exc
            return IdempotentWriteResult("updated", row=profile, response_json=response_json)

    async def has_project_profile(self, owner_user_id: str, project_id: str) -> bool:
        return await self.get_project_profile(owner_user_id, project_id) is not None

    async def create_artifact(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        purpose: str,
        artifact_schema_version: str,
        storage_key: str,
        sha256: str,
        size_bytes: int,
        mime_type: str,
        artifact_id: str | None = None,
        state: str = "reserved",
    ) -> NdtArtifactRow:
        row = NdtArtifactRow(
            artifact_id=artifact_id or uuid4().hex,
            owner_user_id=owner_user_id,
            project_id=project_id,
            purpose=purpose,
            artifact_schema_version=artifact_schema_version,
            storage_key=storage_key,
            sha256=sha256,
            size_bytes=size_bytes,
            mime_type=mime_type,
            state=state,
        )
        return await self._create(row, "Artifact could not be registered.")

    async def get_artifact(self, owner_user_id: str, project_id: str, artifact_id: str) -> NdtArtifactRow | None:
        return await self._get_scoped(NdtArtifactRow, owner_user_id, project_id, "artifact_id", artifact_id)

    async def create_dataset(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        raw_artifact_id: str,
        raw_sha256: str,
        source_format: str,
        dataset_schema_version: str,
        dataset_id: str | None = None,
        source_method: str | None = None,
        metadata_json: dict | None = None,
        validation_json: dict | None = None,
        validation_status: str = "pending",
    ) -> NdtDatasetRow:
        row = NdtDatasetRow(
            dataset_id=dataset_id or uuid4().hex,
            owner_user_id=owner_user_id,
            project_id=project_id,
            raw_artifact_id=raw_artifact_id,
            raw_sha256=raw_sha256,
            source_format=source_format,
            source_method=source_method,
            dataset_schema_version=dataset_schema_version,
            metadata_json=metadata_json or {},
            validation_json=validation_json or {},
            validation_status=validation_status,
        )
        return await self._create(row, "Dataset could not be registered.")

    async def get_dataset(self, owner_user_id: str, project_id: str, dataset_id: str) -> NdtDatasetRow | None:
        return await self._get_scoped(NdtDatasetRow, owner_user_id, project_id, "dataset_id", dataset_id)

    async def list_datasets(self, owner_user_id: str, project_id: str, *, limit: int, offset: int) -> list[NdtDatasetRow]:
        stmt = select(NdtDatasetRow).where(NdtDatasetRow.owner_user_id == owner_user_id, NdtDatasetRow.project_id == project_id).order_by(NdtDatasetRow.created_at.desc(), NdtDatasetRow.dataset_id).limit(limit).offset(offset)
        async with self._sf() as session:
            return list((await session.scalars(stmt)).all())

    async def get_dataset_version(self, owner_user_id: str, project_id: str, dataset_id: str, revision: int) -> dict | None:
        async with self._sf() as session:
            row = await session.get(NdtDatasetVersionRow, (owner_user_id, project_id, dataset_id, revision))
            return row.snapshot_json if row else None

    async def import_dataset_idempotently(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        idempotency_key: str,
        request_hash: str,
        snapshot: dict,
        publish_raw: Callable[[], None],
    ) -> dict:
        """Publish bytes before atomically recording Artifact, Dataset, revision and replay.

        A crash between filesystem publish and SQL commit can leave an orphan.
        Never delete published bytes after an ambiguous commit; a retry is safe.
        """
        async with self._sf() as session:
            claim = await self._claim_in_session(session, owner_user_id=owner_user_id, operation="ndt.dataset.import", idempotency_key=idempotency_key, request_hash=request_hash)
            if not claim.claimed:
                if claim.record.state == "completed" and isinstance(claim.record.response_json, dict):
                    return claim.record.response_json
                raise NdtRepositoryError("Dataset import is still being recovered.")
            publish_raw()
            artifact = NdtArtifactRow(
                artifact_id=snapshot["raw_artifact_id"],
                owner_user_id=owner_user_id,
                project_id=project_id,
                purpose="dataset_raw",
                artifact_schema_version="ndt-raw-v1",
                storage_key=f"{snapshot['raw_artifact_id']}/raw",
                sha256=snapshot["raw_sha256"],
                size_bytes=snapshot["size_bytes"],
                mime_type="application/octet-stream",
                state="ready",
            )
            session.add(artifact)
            await session.flush()
            if companion := snapshot.get("companion"):
                session.add(NdtArtifactRow(
                    artifact_id=companion["artifact_id"], owner_user_id=owner_user_id, project_id=project_id,
                    purpose="dataset_companion", artifact_schema_version="ndt-raw-v1",
                    storage_key=f"{snapshot['raw_artifact_id']}/metadata", sha256=companion["sha256"],
                    size_bytes=companion["size_bytes"], mime_type="application/json", state="ready",
                ))
            row = NdtDatasetRow(
                dataset_id=snapshot["dataset_id"],
                owner_user_id=owner_user_id,
                project_id=project_id,
                raw_artifact_id=artifact.artifact_id,
                raw_sha256=artifact.sha256,
                source_format=snapshot["source_format"],
                source_method="impact_echo",
                dataset_schema_version="ndt-dataset-v1",
                metadata_json={"filename": snapshot["filename"], "parameters": snapshot["parameters"]},
                validation_status=snapshot["validation_status"],
                validation_json={"errors": snapshot["errors"], "validator_version": snapshot["validator_version"]},
            )
            session.add(row)
            await session.flush()
            session.add(NdtDatasetVersionRow(owner_user_id=owner_user_id, project_id=project_id, dataset_id=row.dataset_id, revision=1, snapshot_json=snapshot))
            self._complete_in_session(claim.record, resource_kind="dataset", resource_id=row.dataset_id, resource_revision=1, response_json=snapshot)
            await session.commit()
            return snapshot

    async def validate_dataset_idempotently(self, owner_user_id: str, project_id: str, dataset_id: str, *, expected_revision: int, idempotency_key: str, request_hash: str, snapshot: dict) -> dict:
        async with self._sf() as session:
            claim = await self._claim_in_session(session, owner_user_id=owner_user_id, operation="ndt.dataset.validate", idempotency_key=idempotency_key, request_hash=request_hash)
            if not claim.claimed:
                if claim.record.state == "completed" and isinstance(claim.record.response_json, dict):
                    return claim.record.response_json
                raise NdtRepositoryError("Dataset validation is still being recovered.")
            changed = await session.execute(
                update(NdtDatasetRow)
                .where(NdtDatasetRow.owner_user_id == owner_user_id, NdtDatasetRow.project_id == project_id, NdtDatasetRow.dataset_id == dataset_id, NdtDatasetRow.revision == expected_revision)
                .values(
                    revision=expected_revision + 1,
                    updated_at=_utcnow(),
                    source_format=snapshot["source_format"],
                    metadata_json={"filename": snapshot["filename"], "parameters": snapshot["parameters"], "waveform_format": snapshot["waveform_format"], "waveform": snapshot["waveform"]},
                    validation_status=snapshot["validation_status"],
                    validation_json={"errors": snapshot["errors"], "validator_version": snapshot["validator_version"]},
                )
            )
            if changed.rowcount != 1:
                raise NdtRepositoryError("Dataset has changed; reload before validating.")
            session.add(NdtDatasetVersionRow(owner_user_id=owner_user_id, project_id=project_id, dataset_id=dataset_id, revision=expected_revision + 1, snapshot_json=snapshot))
            self._complete_in_session(claim.record, resource_kind="dataset", resource_id=dataset_id, resource_revision=expected_revision + 1, response_json=snapshot)
            await session.commit()
            return snapshot

    async def create_analysis_request(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        dataset_id: str,
        dataset_revision: int,
        raw_sha256: str,
        recipe_id: str,
        recipe_version: str,
        payload_hash: str,
        analysis_id: str | None = None,
        parameters_json: dict | None = None,
        validation_snapshot_json: dict | None = None,
        idempotency_key: str | None = None,
        state: str = "queued",
    ) -> NdtAnalysisRequestRow:
        row = NdtAnalysisRequestRow(
            analysis_id=analysis_id or uuid4().hex,
            owner_user_id=owner_user_id,
            project_id=project_id,
            dataset_id=dataset_id,
            dataset_revision=dataset_revision,
            raw_sha256=raw_sha256,
            recipe_id=recipe_id,
            recipe_version=recipe_version,
            payload_hash=payload_hash,
            parameters_json=parameters_json or {},
            validation_snapshot_json=validation_snapshot_json or {},
            idempotency_key=idempotency_key,
            state=state,
        )
        return await self._create(row, "Analysis request could not be registered.")

    async def get_analysis_request(
        self,
        owner_user_id: str,
        project_id: str,
        analysis_id: str,
    ) -> NdtAnalysisRequestRow | None:
        return await self._get_scoped(NdtAnalysisRequestRow, owner_user_id, project_id, "analysis_id", analysis_id)

    @staticmethod
    def _analysis_status_query(owner_user_id: str, project_id: str):
        # One SELECT keeps the request and latest attempt in the same read snapshot.
        latest = (
            select(NdtAnalysisAttemptRow.attempt_id)
            .where(
                NdtAnalysisAttemptRow.owner_user_id == NdtAnalysisRequestRow.owner_user_id,
                NdtAnalysisAttemptRow.project_id == NdtAnalysisRequestRow.project_id,
                NdtAnalysisAttemptRow.analysis_id == NdtAnalysisRequestRow.analysis_id,
            )
            .order_by(NdtAnalysisAttemptRow.attempt_number.desc())
            .limit(1)
            .correlate(NdtAnalysisRequestRow)
            .scalar_subquery()
        )
        deleted = select(NdtDeletedResourceRow.resource_id).where(
            NdtDeletedResourceRow.owner_user_id == NdtAnalysisRequestRow.owner_user_id,
            NdtDeletedResourceRow.kind == "analysis",
            NdtDeletedResourceRow.resource_id == NdtAnalysisRequestRow.analysis_id,
        ).exists()
        return (
            select(NdtAnalysisRequestRow, NdtAnalysisAttemptRow)
            .outerjoin(NdtAnalysisAttemptRow, NdtAnalysisAttemptRow.attempt_id == latest)
            .where(NdtAnalysisRequestRow.owner_user_id == owner_user_id, NdtAnalysisRequestRow.project_id == project_id, ~deleted)
        )

    @staticmethod
    def _analysis_snapshot(row: NdtAnalysisRequestRow, attempt: NdtAnalysisAttemptRow | None) -> dict:
        snapshot = row.validation_snapshot_json
        return {
            "analysis_id": row.analysis_id,
            "project_id": row.project_id,
            "dataset_id": row.dataset_id,
            "dataset_version": row.dataset_revision,
            "raw_sha256": row.raw_sha256,
            "recipe_id": row.recipe_id,
            "recipe_version": row.recipe_version,
            "software_id": snapshot.get("software_id"),
            "operation_id": snapshot.get("operation_id"),
            "skill_name": snapshot.get("skill_name"),
            "source_plan_version_id": snapshot.get("request", {}).get("source_plan_version_id"),
            "state": row.state,
            "revision": row.revision,
            "attempt": None if attempt is None else {"attempt_id": attempt.attempt_id, "attempt_number": attempt.attempt_number, "state": attempt.state},
            "progress": None,
            "filename": snapshot.get("dataset", {}).get("filename"),
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }

    async def get_analysis_status(self, owner_user_id: str, project_id: str, analysis_id: str) -> dict | None:
        async with self._sf() as session:
            rows = (await session.execute(self._analysis_status_query(owner_user_id, project_id).where(NdtAnalysisRequestRow.analysis_id == analysis_id))).one_or_none()
            return self._analysis_snapshot(*rows) if rows is not None else None

    async def list_analysis_statuses(self, owner_user_id: str, project_id: str, *, limit: int, offset: int) -> list[dict]:
        async with self._sf() as session:
            query = self._analysis_status_query(owner_user_id, project_id).order_by(NdtAnalysisRequestRow.created_at.desc(), NdtAnalysisRequestRow.analysis_id.desc()).limit(limit).offset(offset)
            return [self._analysis_snapshot(*rows) for rows in (await session.execute(query)).all()]

    async def delete_analysis_result(self, owner_user_id: str, project_id: str, analysis_id: str, *, expected_revision: int) -> None:
        async with self._sf() as session:
            deleted = await session.get(NdtDeletedResourceRow, (owner_user_id, "analysis", analysis_id))
            if deleted is not None:
                return
            row = await session.scalar(
                select(NdtAnalysisRequestRow).where(
                    NdtAnalysisRequestRow.owner_user_id == owner_user_id,
                    NdtAnalysisRequestRow.project_id == project_id,
                    NdtAnalysisRequestRow.analysis_id == analysis_id,
                )
            )
            if row is None:
                raise NdtRepositoryError("Analysis result not found.")
            if row.revision != expected_revision or row.state not in {"succeeded", "failed", "cancelled", "needs_attention"}:
                raise NdtRepositoryError("Analysis changed or is still running; reload before deleting.")
            session.add(NdtDeletedResourceRow(owner_user_id=owner_user_id, kind="analysis", resource_id=analysis_id))
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                if await session.get(NdtDeletedResourceRow, (owner_user_id, "analysis", analysis_id)) is None:
                    raise

    async def cancel_analysis_idempotently(self, owner_user_id: str, project_id: str, analysis_id: str, *, expected_revision: int, idempotency_key: str, request_hash: str) -> dict:
        """Record intent only; an executing attempt requires later stop confirmation."""
        async with self._sf() as session:
            claim = await self._claim_in_session(session, owner_user_id=owner_user_id, operation="ndt.analysis.cancel", idempotency_key=idempotency_key, request_hash=request_hash)
            if not claim.claimed:
                if claim.record.state == "completed" and isinstance(claim.record.response_json, dict):
                    return claim.record.response_json
                raise NdtRepositoryError("Analysis cancellation is still being recovered.")
            # Until the worker supplies a verified stop/retry contract, only a queued
            # request with no attempt can be declared cancelled here.
            has_attempt = (
                select(NdtAnalysisAttemptRow.attempt_id)
                .where(
                    NdtAnalysisAttemptRow.owner_user_id == owner_user_id,
                    NdtAnalysisAttemptRow.project_id == project_id,
                    NdtAnalysisAttemptRow.analysis_id == analysis_id,
                )
                .exists()
            )
            transition = NdtAnalysisRequestRow.state.in_(("queued", "running"))
            changed = await session.execute(
                update(NdtAnalysisRequestRow)
                .where(
                    NdtAnalysisRequestRow.owner_user_id == owner_user_id,
                    NdtAnalysisRequestRow.project_id == project_id,
                    NdtAnalysisRequestRow.analysis_id == analysis_id,
                    NdtAnalysisRequestRow.revision == expected_revision,
                    NdtAnalysisRequestRow.state.in_(("queued", "running", "cancel_requested", "cancelled")),
                    (NdtAnalysisRequestRow.state != "queued") | ~has_attempt,
                )
                .values(
                    state=case((NdtAnalysisRequestRow.state == "queued", "cancelled"), (NdtAnalysisRequestRow.state == "running", "cancel_requested"), else_=NdtAnalysisRequestRow.state),
                    revision=case((transition, NdtAnalysisRequestRow.revision + 1), else_=NdtAnalysisRequestRow.revision),
                    updated_at=case((transition, _utcnow()), else_=NdtAnalysisRequestRow.updated_at),
                )
            )
            if changed.rowcount != 1:
                raise NdtRepositoryError("Analysis changed or cannot be safely cancelled; reload its status.")
            rows = (await session.execute(self._analysis_status_query(owner_user_id, project_id).where(NdtAnalysisRequestRow.analysis_id == analysis_id))).one()
            snapshot = self._analysis_snapshot(*rows)
            self._complete_in_session(claim.record, resource_kind="analysis", resource_id=analysis_id, resource_revision=snapshot["revision"], response_json=snapshot)
            await session.commit()
            return snapshot

    async def create_evidence_ref(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        scope: str,
        source_hash: str,
        access_policy: str,
        evidence_schema_version: str,
        evidence_ref_id: str | None = None,
        snapshot_json: dict | None = None,
        standard_code: str | None = None,
        standard_version: str | None = None,
        clause_locator: str | None = None,
        index_generation: str | None = None,
    ) -> NdtEvidenceRefRow:
        row = NdtEvidenceRefRow(
            evidence_ref_id=evidence_ref_id or uuid4().hex,
            owner_user_id=owner_user_id,
            project_id=project_id,
            scope=scope,
            source_hash=source_hash,
            access_policy=access_policy,
            evidence_schema_version=evidence_schema_version,
            snapshot_json=snapshot_json or {},
            standard_code=standard_code,
            standard_version=standard_version,
            clause_locator=clause_locator,
            index_generation=index_generation,
            retrieved_at=_utcnow(),
        )
        return await self._create(row, "Evidence reference could not be registered.")

    async def get_evidence_ref(self, owner_user_id: str, project_id: str, evidence_ref_id: str) -> NdtEvidenceRefRow | None:
        return await self._get_scoped(NdtEvidenceRefRow, owner_user_id, project_id, "evidence_ref_id", evidence_ref_id)

    async def publish_analysis_result_idempotently(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        source_project_id: str,
        source_analysis_id: str,
        source_result_id: str,
        source_result_hash: str,
        title: str,
        snapshot: dict,
        idempotency_key: str,
        request_hash: str,
        response_json_factory: Callable[[NdtPublishedAnalysisResultRow], dict],
    ) -> IdempotentWriteResult[NdtPublishedAnalysisResultRow]:
        async with self._sf() as session:
            claim = await self._claim_in_session(
                session,
                owner_user_id=owner_user_id,
                operation="ndt.analysis.publish",
                idempotency_key=idempotency_key,
                request_hash=request_hash,
            )
            if not claim.claimed:
                if claim.record.state == "completed" and isinstance(claim.record.response_json, dict):
                    return IdempotentWriteResult("replayed", response_json=claim.record.response_json)
                raise NdtRepositoryError("Analysis result publication is still being recovered.")
            source = await session.scalar(
                select(NdtAnalysisResultRow).where(
                    NdtAnalysisResultRow.owner_user_id == owner_user_id,
                    NdtAnalysisResultRow.project_id == source_project_id,
                    NdtAnalysisResultRow.analysis_id == source_analysis_id,
                    NdtAnalysisResultRow.result_id == source_result_id,
                    NdtAnalysisResultRow.result_hash == source_result_hash,
                    NdtAnalysisResultRow.accepted_at.is_not(None),
                )
            )
            if source is None:
                await session.rollback()
                return IdempotentWriteResult("not_found")
            existing = await session.scalar(
                select(NdtPublishedAnalysisResultRow).where(
                    NdtPublishedAnalysisResultRow.owner_user_id == owner_user_id,
                    NdtPublishedAnalysisResultRow.project_id == project_id,
                    NdtPublishedAnalysisResultRow.source_result_id == source_result_id,
                )
            )
            if existing is not None:
                if existing.title != title or existing.source_result_hash != source_result_hash:
                    await session.rollback()
                    raise NdtRepositoryError("This analysis result is already published to the project.")
                response_json = response_json_factory(existing)
                self._complete_in_session(
                    claim.record,
                    resource_kind="published_analysis_result",
                    resource_id=existing.published_result_id,
                    resource_revision=1,
                    response_json=response_json,
                )
                await session.commit()
                return IdempotentWriteResult("replayed", row=existing, response_json=response_json)
            recipe = (await session.execute(select(
                NdtAnalysisRequestRow.recipe_id, NdtAnalysisRequestRow.recipe_version, NdtAnalysisRequestRow.validation_snapshot_json,
            ).where(
                NdtAnalysisRequestRow.owner_user_id == owner_user_id,
                NdtAnalysisRequestRow.project_id == source_project_id,
                NdtAnalysisRequestRow.analysis_id == source_analysis_id,
            ))).one_or_none()
            if recipe is not None:
                recipe_id, recipe_version, validation_snapshot = recipe
                await self._validate_native_project_method(session, owner_user_id, project_id, recipe_id, recipe_version, validation_snapshot.get("method_conflicts"))
            row = NdtPublishedAnalysisResultRow(
                published_result_id=uuid4().hex,
                owner_user_id=owner_user_id,
                project_id=project_id,
                source_project_id=source_project_id,
                source_analysis_id=source_analysis_id,
                source_result_id=source_result_id,
                title=title,
                snapshot_json=snapshot,
                source_result_hash=source_result_hash,
            )
            session.add(row)
            try:
                await session.flush()
                response_json = response_json_factory(row)
                self._complete_in_session(
                    claim.record,
                    resource_kind="published_analysis_result",
                    resource_id=row.published_result_id,
                    resource_revision=1,
                    response_json=response_json,
                )
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise NdtRepositoryError("Analysis result could not be published.") from exc
            return IdempotentWriteResult("created", row=row, response_json=response_json)

    async def list_published_analysis_results(self, owner_user_id: str, project_id: str) -> list[NdtPublishedAnalysisResultRow]:
        async with self._sf() as session:
            rows = await session.scalars(
                select(NdtPublishedAnalysisResultRow)
                .where(
                    NdtPublishedAnalysisResultRow.owner_user_id == owner_user_id,
                    NdtPublishedAnalysisResultRow.project_id == project_id,
                )
                .order_by(NdtPublishedAnalysisResultRow.published_at.desc(), NdtPublishedAnalysisResultRow.published_result_id.desc())
            )
            return list(rows)

    async def get_published_analysis_result(self, owner_user_id: str, project_id: str, published_result_id: str) -> NdtPublishedAnalysisResultRow | None:
        return await self._get_scoped(NdtPublishedAnalysisResultRow, owner_user_id, project_id, "published_result_id", published_result_id)

    async def create_deliverable_idempotently(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        deliverable_type: str,
        title: str,
        content: str,
        analysis_result_ids: list[str] | None = None,
        published_result_ids: list[str] | None = None,
        source_plan_version_id: str | None = None,
        evidence_ref_ids: list[str] | None = None,
        template_reference: dict | None = None,
        operation: str,
        idempotency_key: str,
        request_hash: str,
        response_json_factory: Callable[[NdtDeliverableRow, NdtDeliverableVersionRow], dict],
        enforce_report_policy: bool = False,
        preview_scope: tuple[str, str] | None = None,
        expected_registered_specimens: tuple[str, ...] | None = None,
    ) -> IdempotentWriteResult[NdtDeliverableRow]:
        analysis_result_ids = analysis_result_ids or []
        published_result_ids = published_result_ids or []
        evidence_ref_ids = evidence_ref_ids or []
        if deliverable_type != "report" and source_plan_version_id is not None:
            raise NdtRepositoryError("Only reports can cite a source plan version.")
        async with self._sf() as session:
            claim = await self._claim_in_session(
                session,
                owner_user_id=owner_user_id,
                operation=operation,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
            )
            if not claim.claimed:
                if claim.record.state == "completed" and isinstance(claim.record.response_json, dict):
                    return IdempotentWriteResult("replayed", response_json=claim.record.response_json)
                raise NdtRepositoryError("A matching request is still being recovered.")

            preview = await _preview_for_write(session, owner_user_id, project_id, preview_scope,
                                               kind=deliverable_type, content=content)
            template = None
            if template_reference:
                import asyncio

                from app.ndt.kb.schemas import LibraryReference
                from app.ndt.kb.templates import load_template
                purpose = "external_model" if enforce_report_policy or preview is not None else "display"
                try:
                    template = await asyncio.to_thread(load_template, owner_user_id, LibraryReference.model_validate(template_reference), deliverable_type,
                                                        purpose=purpose)
                except (PermissionError, ValueError, KeyError) as exc:
                    if preview is None:
                        raise
                    raise NdtRepositoryError("报告预览所用模板已不可用，请重新生成预览。") from exc
            await self._validate_result_references(session, owner_user_id, project_id, analysis_result_ids, published_result_ids)
            if enforce_report_policy and deliverable_type == "report":
                await self._validate_agent_report(session, owner_user_id, project_id, content=content, title=title,
                    result_ids=analysis_result_ids, published_result_ids=published_result_ids)
            row = NdtDeliverableRow(
                deliverable_id=uuid4().hex,
                owner_user_id=owner_user_id,
                project_id=project_id,
                deliverable_type=deliverable_type,
                title=title,
                status="draft",
                current_version_id=None,
                revision=1,
            )
            session.add(row)
            try:
                await session.flush()
                if deliverable_type == "report":
                    source_plan_version_id = await self._result_plan_version(session, owner_user_id, project_id, analysis_result_ids, source_plan_version_id)
                version = NdtDeliverableVersionRow(
                    deliverable_version_id=uuid4().hex,
                    owner_user_id=owner_user_id,
                    project_id=project_id,
                    deliverable_id=row.deliverable_id,
                    version_number=1,
                    content=content,
                    content_hash=content_hash(content),
                    project_facts_snapshot_json=await self._project_facts_snapshot(session, owner_user_id, project_id,
                        expected_registered_specimens=expected_registered_specimens),
                    template_version=(template["template_id"] + ":" + template["revision"]) if template else None,
                )
                if template:
                    version.project_facts_snapshot_json = {**version.project_facts_snapshot_json, "template": template}
                _snapshot_preview(version, preview)
                session.add(version)
                await session.flush()
                await self._attach_version_results(session, owner_user_id, project_id, version.deliverable_version_id, analysis_result_ids)
                await self._attach_version_published_results(session, owner_user_id, project_id, version.deliverable_version_id, published_result_ids)
                await self._attach_version_plan(session, owner_user_id, project_id, version.deliverable_version_id, source_plan_version_id)
                await self._attach_version_evidence_refs(session, owner_user_id, project_id, version.deliverable_version_id, evidence_ref_ids)
                if preview is not None and not await mark_preview_saved(session, preview, row, version):
                    raise NdtRepositoryError("This report preview already has a save receipt.")
                row.current_version_id = version.deliverable_version_id
                response_json = response_json_factory(row, version)
                self._complete_in_session(
                    claim.record,
                    resource_kind="deliverable",
                    resource_id=row.deliverable_id,
                    resource_revision=row.revision,
                    response_json=response_json,
                )
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise NdtRepositoryError("Deliverable could not be registered.") from exc
            return IdempotentWriteResult(
                "created",
                row=row,
                deliverable_version=version,
                response_json=response_json,
            )

    async def get_deliverable(
        self,
        owner_user_id: str,
        project_id: str,
        deliverable_id: str,
    ) -> NdtDeliverableRow | None:
        return await self._get_scoped(NdtDeliverableRow, owner_user_id, project_id, "deliverable_id", deliverable_id)

    async def get_deliverable_by_id(self, owner_user_id: str, deliverable_id: str) -> NdtDeliverableRow | None:
        stmt = select(NdtDeliverableRow).where(
            NdtDeliverableRow.owner_user_id == owner_user_id,
            NdtDeliverableRow.deliverable_id == deliverable_id,
        )
        async with self._sf() as session:
            return (await session.execute(stmt)).scalar_one_or_none()

    async def list_deliverables(self, owner_user_id: str, project_id: str) -> list[NdtDeliverableRow]:
        stmt = select(NdtDeliverableRow).where(NdtDeliverableRow.owner_user_id == owner_user_id, NdtDeliverableRow.project_id == project_id).order_by(NdtDeliverableRow.updated_at.desc(), NdtDeliverableRow.created_at.desc())
        async with self._sf() as session:
            return list((await session.execute(stmt)).scalars())

    async def get_current_deliverable_version(
        self,
        owner_user_id: str,
        project_id: str,
        deliverable: NdtDeliverableRow,
    ) -> NdtDeliverableVersionRow | None:
        if not deliverable.current_version_id:
            return None
        return await self.get_deliverable_version(
            owner_user_id,
            project_id,
            deliverable.deliverable_id,
            deliverable.current_version_id,
        )

    async def get_deliverable_version(
        self,
        owner_user_id: str,
        project_id: str,
        deliverable_id: str,
        deliverable_version_id: str | int,
    ) -> NdtDeliverableVersionRow | None:
        version_match = (NdtDeliverableVersionRow.version_number == deliverable_version_id
                         if isinstance(deliverable_version_id, int)
                         else NdtDeliverableVersionRow.deliverable_version_id == deliverable_version_id)
        stmt = select(NdtDeliverableVersionRow).where(
            NdtDeliverableVersionRow.owner_user_id == owner_user_id,
            NdtDeliverableVersionRow.project_id == project_id,
            NdtDeliverableVersionRow.deliverable_id == deliverable_id,
            version_match,
        )
        async with self._sf() as session:
            return (await session.execute(stmt)).scalar_one_or_none()

    async def get_plan_version(self, owner_user_id: str, project_id: str, version_id: str) -> NdtDeliverableVersionRow | None:
        async with self._sf() as session:
            version = await session.scalar(select(NdtDeliverableVersionRow).where(
                NdtDeliverableVersionRow.owner_user_id == owner_user_id,
                NdtDeliverableVersionRow.project_id == project_id,
                NdtDeliverableVersionRow.deliverable_version_id == version_id,
            ))
            if version is None:
                return None
            head = await session.scalar(select(NdtDeliverableRow).where(
                NdtDeliverableRow.owner_user_id == owner_user_id,
                NdtDeliverableRow.project_id == project_id,
                NdtDeliverableRow.deliverable_id == version.deliverable_id,
                NdtDeliverableRow.deliverable_type == "plan",
            ))
            return version if head is not None else None

    async def list_deliverable_versions(
        self,
        owner_user_id: str,
        project_id: str,
        deliverable_id: str,
    ) -> list[NdtDeliverableVersionRow]:
        stmt = (
            select(NdtDeliverableVersionRow)
            .where(
                NdtDeliverableVersionRow.owner_user_id == owner_user_id,
                NdtDeliverableVersionRow.project_id == project_id,
                NdtDeliverableVersionRow.deliverable_id == deliverable_id,
            )
            .order_by(NdtDeliverableVersionRow.version_number.desc())
        )
        async with self._sf() as session:
            return list((await session.execute(stmt)).scalars())

    async def get_version_result_ids(self, owner_user_id: str, project_id: str, version_id: str) -> list[str]:
        async with self._sf() as session:
            return await self._version_result_ids(session, owner_user_id, project_id, version_id)

    async def get_version_published_result_ids(self, owner_user_id: str, project_id: str, version_id: str) -> list[str]:
        async with self._sf() as session:
            return await self._version_published_result_ids(session, owner_user_id, project_id, version_id)

    async def get_version_source_plan_id(self, owner_user_id: str, project_id: str, version_id: str) -> str | None:
        async with self._sf() as session:
            return await self._version_plan_id(session, owner_user_id, project_id, version_id)

    async def get_version_evidence_ref_ids(self, owner_user_id: str, project_id: str, version_id: str) -> list[str]:
        async with self._sf() as session:
            return await self._version_evidence_ref_ids(session, owner_user_id, project_id, version_id)

    async def get_document_preview(self, owner: str, project: str, thread: str, preview_id: str):
        async with self._sf() as session:
            return await session.scalar(preview_query(owner, project, thread, preview_id))

    async def get_project_preview_evidence(self, owner: str, project: str, ref_ids: list[str]):
        if not ref_ids:
            return []
        async with self._sf() as session:
            return list(await session.scalars(select(NdtEvidenceRefRow).where(
                NdtEvidenceRefRow.owner_user_id == owner, NdtEvidenceRefRow.project_id == project,
                NdtEvidenceRefRow.evidence_ref_id.in_(ref_ids),
            )))

    async def get_version_evidence_refs(self, owner_user_id: str, project_id: str, version_id: str) -> list[NdtEvidenceRefRow]:
        async with self._sf() as session:
            ids = await self._version_evidence_ref_ids(session, owner_user_id, project_id, version_id)
            rows = []
            for evidence_ref_id in ids:
                row = await session.scalar(select(NdtEvidenceRefRow).where(
                    NdtEvidenceRefRow.owner_user_id == owner_user_id,
                    NdtEvidenceRefRow.project_id == project_id,
                    NdtEvidenceRefRow.evidence_ref_id == evidence_ref_id,
                ))
                if row is not None:
                    rows.append(row)
            return rows

    async def get_version_analysis_lineage(self, owner_user_id: str, project_id: str, version_id: str) -> list[dict]:
        async with self._sf() as session:
            linked_ids = await self._version_result_ids(session, owner_user_id, project_id, version_id)
            lineage = []
            for result_id in linked_ids:
                result = await session.scalar(select(NdtAnalysisResultRow).where(
                    NdtAnalysisResultRow.owner_user_id == owner_user_id,
                    NdtAnalysisResultRow.project_id == project_id,
                    NdtAnalysisResultRow.result_id == result_id,
                ))
                request = await session.scalar(select(NdtAnalysisRequestRow).where(
                    NdtAnalysisRequestRow.owner_user_id == owner_user_id,
                    NdtAnalysisRequestRow.project_id == project_id,
                    NdtAnalysisRequestRow.analysis_id == result.analysis_id,
                ))
                lineage.append({
                    "result_id": result_id,
                    "analysis_id": result.analysis_id,
                    "source_plan_version_id": request.validation_snapshot_json.get("request", {}).get("source_plan_version_id"),
                    "dataset_id": request.dataset_id,
                    "dataset_version": request.dataset_revision,
                    "raw_sha256": request.raw_sha256,
                    "recipe_id": request.recipe_id,
                    "recipe_version": request.recipe_version,
                    "output_sha256": result.output_sha256,
                })
            return lineage

    async def get_version_published_lineage(self, owner_user_id: str, project_id: str, version_id: str) -> list[dict]:
        async with self._sf() as session:
            linked_ids = await self._version_published_result_ids(session, owner_user_id, project_id, version_id)
            lineage = []
            for published_id in linked_ids:
                published = await session.scalar(select(NdtPublishedAnalysisResultRow).where(
                    NdtPublishedAnalysisResultRow.owner_user_id == owner_user_id,
                    NdtPublishedAnalysisResultRow.project_id == project_id,
                    NdtPublishedAnalysisResultRow.published_result_id == published_id,
                ))
                provenance = published.snapshot_json.get("provenance")
                provenance = provenance if isinstance(provenance, dict) else {}
                request = provenance.get("request")
                request = request if isinstance(request, dict) else {}
                lineage.append({
                    "published_result_id": published_id,
                    "source_project_id": published.source_project_id,
                    "analysis_id": published.source_analysis_id,
                    "result_id": published.source_result_id,
                    "result_hash": published.source_result_hash,
                    "source_plan_version_id": request.get("source_plan_version_id"),
                    "dataset_id": request.get("dataset_id"),
                    "dataset_version": request.get("dataset_version"),
                    "raw_sha256": request.get("raw_sha256"),
                })
            return lineage

    async def get_version_revalidation_reasons(self, owner_user_id: str, project_id: str, version: NdtDeliverableVersionRow, source_plan_version_id: str | None, analysis_lineage: list[dict], published_lineage: list[dict]) -> list[str]:
        reasons = []
        async with self._sf() as session:
            profile = await session.scalar(select(NdtProjectProfileRow).where(
                NdtProjectProfileRow.owner_user_id == owner_user_id,
                NdtProjectProfileRow.project_id == project_id,
            ))
            pinned_revision = version.project_facts_snapshot_json.get("project_revision")
            if pinned_revision is None:
                reasons.append("project_facts_not_pinned")
            elif profile is None or profile.revision != pinned_revision:
                reasons.append("project_facts_changed")
            if source_plan_version_id:
                source = await session.scalar(select(NdtDeliverableVersionRow).where(
                    NdtDeliverableVersionRow.owner_user_id == owner_user_id,
                    NdtDeliverableVersionRow.project_id == project_id,
                    NdtDeliverableVersionRow.deliverable_version_id == source_plan_version_id,
                ))
                head = None if source is None else await session.scalar(select(NdtDeliverableRow).where(
                    NdtDeliverableRow.owner_user_id == owner_user_id,
                    NdtDeliverableRow.project_id == project_id,
                    NdtDeliverableRow.deliverable_id == source.deliverable_id,
                ))
                deleted_plan = None if head is None else await session.scalar(select(NdtDeletedResourceRow.resource_id).where(
                    NdtDeletedResourceRow.owner_user_id == owner_user_id,
                    NdtDeletedResourceRow.kind == "deliverable",
                    NdtDeletedResourceRow.resource_id == head.deliverable_id,
                ))
                if head is None or deleted_plan is not None or head.current_version_id != source_plan_version_id:
                    reasons.append("source_plan_changed")
            for entry in analysis_lineage:
                if source_plan_version_id and entry["source_plan_version_id"] is None:
                    reasons.append("analysis_plan_unpinned:" + entry["result_id"])
                elif source_plan_version_id and entry["source_plan_version_id"] != source_plan_version_id:
                    reasons.append("analysis_plan_mismatch:" + entry["result_id"])
                dataset = await session.scalar(select(NdtDatasetRow).where(
                    NdtDatasetRow.owner_user_id == owner_user_id,
                    NdtDatasetRow.project_id == project_id,
                    NdtDatasetRow.dataset_id == entry["dataset_id"],
                ))
                if dataset is None or dataset.revision != entry["dataset_version"]:
                    reasons.append("dataset_changed:" + entry["dataset_id"])
            for entry in published_lineage:
                if not entry["dataset_id"] or not entry["dataset_version"]:
                    reasons.append("published_lineage_incomplete:" + entry["published_result_id"])
                    continue
                dataset = await session.scalar(select(NdtDatasetRow).where(
                    NdtDatasetRow.owner_user_id == owner_user_id,
                    NdtDatasetRow.project_id == entry["source_project_id"],
                    NdtDatasetRow.dataset_id == entry["dataset_id"],
                ))
                if dataset is None or dataset.revision != entry["dataset_version"]:
                    reasons.append("source_dataset_changed:" + entry["source_project_id"] + ":" + entry["dataset_id"])
        return list(dict.fromkeys(reasons))

    async def get_accepted_result_by_id(self, owner_user_id: str, project_id: str, result_id: str) -> NdtAnalysisResultRow | None:
        async with self._sf() as session:
            return await session.scalar(
                select(NdtAnalysisResultRow).where(
                    NdtAnalysisResultRow.owner_user_id == owner_user_id,
                    NdtAnalysisResultRow.project_id == project_id,
                    NdtAnalysisResultRow.result_id == result_id,
                    NdtAnalysisResultRow.accepted_at.is_not(None),
                )
            )

    async def _update_deliverable_idempotently(
        self,
        owner_user_id: str,
        project_id: str,
        deliverable_id: str,
        *,
        expected_revision: int,
        content: str | None,
        title: str | None,
        analysis_result_ids: list[str] | None,
        published_result_ids: list[str] | None,
        source_plan_version_id: str | None,
        source_plan_version_supplied: bool,
        evidence_ref_ids: list[str] | None,
        operation: str,
        idempotency_key: str,
        request_hash: str,
        resource_kind: str,
        resource_id_factory: Callable[[NdtDeliverableRow, NdtDeliverableVersionRow], str],
        response_json_factory: Callable[[NdtDeliverableRow, NdtDeliverableVersionRow, list[str], list[str], str | None, list[str]], dict],
        enforce_report_policy: bool = False,
        preview_scope: tuple[str, str] | None = None,
        expected_registered_specimens: tuple[str, ...] | None = None,
    ) -> IdempotentWriteResult[NdtDeliverableRow]:
        async with self._sf() as session:
            claim = await self._claim_in_session(
                session,
                owner_user_id=owner_user_id,
                operation=operation,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
            )
            if not claim.claimed:
                if claim.record.state == "completed" and isinstance(claim.record.response_json, dict):
                    return IdempotentWriteResult("replayed", response_json=claim.record.response_json)
                raise NdtRepositoryError("A matching request is still being recovered.")

            head = await session.scalar(
                select(NdtDeliverableRow).where(
                    NdtDeliverableRow.owner_user_id == owner_user_id,
                    NdtDeliverableRow.project_id == project_id,
                    NdtDeliverableRow.deliverable_id == deliverable_id,
                )
            )
            if head is None:
                await session.rollback()
                return IdempotentWriteResult("not_found")
            if head.revision != expected_revision or head.status != "draft":
                await session.rollback()
                return IdempotentWriteResult("conflict")
            if not head.current_version_id:
                await session.rollback()
                raise NdtRepositoryError("Deliverable has no current immutable version.")
            current = await session.scalar(
                select(NdtDeliverableVersionRow).where(
                    NdtDeliverableVersionRow.owner_user_id == owner_user_id,
                    NdtDeliverableVersionRow.project_id == project_id,
                    NdtDeliverableVersionRow.deliverable_id == deliverable_id,
                    NdtDeliverableVersionRow.deliverable_version_id == head.current_version_id,
                )
            )
            if current is None:
                await session.rollback()
                raise NdtRepositoryError("Deliverable current version is missing.")

            next_revision = expected_revision + 1
            next_content = current.content if content is None else content
            next_title = head.title if title is None else title
            preview = await _preview_for_write(session, owner_user_id, project_id, preview_scope, kind=head.deliverable_type,
                                               content=next_content, deliverable_id=deliverable_id, current=current)
            next_result_ids = analysis_result_ids if analysis_result_ids is not None else await self._version_result_ids(session, owner_user_id, project_id, current.deliverable_version_id)
            next_published_result_ids = published_result_ids if published_result_ids is not None else await self._version_published_result_ids(session, owner_user_id, project_id, current.deliverable_version_id)
            next_plan_version_id = source_plan_version_id if source_plan_version_supplied else await self._version_plan_id(session, owner_user_id, project_id, current.deliverable_version_id)
            next_evidence_ref_ids = evidence_ref_ids if evidence_ref_ids is not None else await self._version_evidence_ref_ids(session, owner_user_id, project_id, current.deliverable_version_id)
            await self._validate_result_references(session, owner_user_id, project_id, next_result_ids, next_published_result_ids)
            if enforce_report_policy and head.deliverable_type == "report":
                await self._validate_agent_report(session, owner_user_id, project_id, content=next_content, title=next_title,
                    result_ids=next_result_ids, published_result_ids=next_published_result_ids, deliverable_id=deliverable_id)
            if head.deliverable_type != "report" and next_plan_version_id is not None:
                raise NdtRepositoryError("Only reports can cite a source plan version.")
            if head.deliverable_type == "report":
                next_plan_version_id = await self._result_plan_version(session, owner_user_id, project_id, next_result_ids, next_plan_version_id)
            version = NdtDeliverableVersionRow(
                deliverable_version_id=uuid4().hex,
                owner_user_id=owner_user_id,
                project_id=project_id,
                deliverable_id=deliverable_id,
                version_number=next_revision,
                content=next_content,
                content_hash=content_hash(next_content),
                project_facts_snapshot_json=await self._project_facts_snapshot(session, owner_user_id, project_id,
                    expected_registered_specimens=expected_registered_specimens),
                template_version=current.template_version,
                prompt_version=current.prompt_version,
            )
            if current.project_facts_snapshot_json.get("template"):
                version.project_facts_snapshot_json = {**version.project_facts_snapshot_json, "template": current.project_facts_snapshot_json["template"]}
            _snapshot_preview(version, preview, previous=current)
            session.add(version)
            try:
                await session.flush()
                await self._attach_version_results(session, owner_user_id, project_id, version.deliverable_version_id, next_result_ids)
                await self._attach_version_published_results(session, owner_user_id, project_id, version.deliverable_version_id, next_published_result_ids)
                await self._attach_version_plan(session, owner_user_id, project_id, version.deliverable_version_id, next_plan_version_id)
                await self._attach_version_evidence_refs(session, owner_user_id, project_id, version.deliverable_version_id, next_evidence_ref_ids)
                updated_at = _utcnow()
                result = await session.execute(
                    update(NdtDeliverableRow)
                    .where(
                        NdtDeliverableRow.owner_user_id == owner_user_id,
                        NdtDeliverableRow.project_id == project_id,
                        NdtDeliverableRow.deliverable_id == deliverable_id,
                        NdtDeliverableRow.revision == expected_revision,
                        NdtDeliverableRow.status == "draft",
                    )
                    .values(
                        title=next_title,
                        revision=next_revision,
                        current_version_id=version.deliverable_version_id,
                        updated_at=updated_at,
                    )
                )
                if result.rowcount != 1:
                    await session.rollback()
                    return IdempotentWriteResult("conflict")
                head.title = next_title
                head.revision = next_revision
                head.current_version_id = version.deliverable_version_id
                head.updated_at = updated_at
                if preview is not None and not await mark_preview_saved(session, preview, head, version):
                    raise NdtRepositoryError("This report preview already has a save receipt.")
                response_json = response_json_factory(head, version, next_result_ids, next_published_result_ids, next_plan_version_id, next_evidence_ref_ids)
                self._complete_in_session(
                    claim.record,
                    resource_kind=resource_kind,
                    resource_id=resource_id_factory(head, version),
                    resource_revision=head.revision,
                    response_json=response_json,
                )
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise NdtRepositoryError("Deliverable could not be updated.") from exc
            return IdempotentWriteResult(
                "updated",
                row=head,
                deliverable_version=version,
                response_json=response_json,
            )

    async def update_deliverable_idempotently(
        self,
        owner_user_id: str,
        project_id: str,
        deliverable_id: str,
        *,
        expected_revision: int,
        content: str | None,
        title: str | None,
        analysis_result_ids: list[str] | None,
        published_result_ids: list[str] | None,
        source_plan_version_id: str | None,
        source_plan_version_supplied: bool,
        evidence_ref_ids: list[str] | None,
        operation: str,
        idempotency_key: str,
        request_hash: str,
        response_json_factory: Callable[[NdtDeliverableRow, NdtDeliverableVersionRow, list[str], list[str], str | None, list[str]], dict],
        enforce_report_policy: bool = False,
        preview_scope: tuple[str, str] | None = None,
        expected_registered_specimens: tuple[str, ...] | None = None,
    ) -> IdempotentWriteResult[NdtDeliverableRow]:
        return await self._update_deliverable_idempotently(
            owner_user_id,
            project_id,
            deliverable_id,
            expected_revision=expected_revision,
            content=content,
            title=title,
            analysis_result_ids=analysis_result_ids,
            published_result_ids=published_result_ids,
            source_plan_version_id=source_plan_version_id,
            source_plan_version_supplied=source_plan_version_supplied,
            evidence_ref_ids=evidence_ref_ids,
            operation=operation,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            resource_kind="deliverable",
            resource_id_factory=lambda row, _version: row.deliverable_id,
            response_json_factory=response_json_factory,
            enforce_report_policy=enforce_report_policy,
            preview_scope=preview_scope,
            expected_registered_specimens=expected_registered_specimens,
        )

    async def create_deliverable_version_idempotently(
        self,
        owner_user_id: str,
        project_id: str,
        deliverable_id: str,
        *,
        expected_revision: int,
        operation: str,
        idempotency_key: str,
        request_hash: str,
        response_json_factory: Callable[[NdtDeliverableRow, NdtDeliverableVersionRow, list[str], list[str], str | None, list[str]], dict],
    ) -> IdempotentWriteResult[NdtDeliverableRow]:
        return await self._update_deliverable_idempotently(
            owner_user_id,
            project_id,
            deliverable_id,
            expected_revision=expected_revision,
            content=None,
            title=None,
            analysis_result_ids=None,
            published_result_ids=None,
            source_plan_version_id=None,
            source_plan_version_supplied=False,
            evidence_ref_ids=None,
            operation=operation,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            resource_kind="deliverable_version",
            resource_id_factory=lambda _row, version: version.deliverable_version_id,
            response_json_factory=response_json_factory,
        )

    async def get_idempotency(
        self,
        owner_user_id: str,
        operation: str,
        idempotency_key: str,
    ) -> NdtIdempotencyRecordRow | None:
        async with self._sf() as session:
            return await session.get(NdtIdempotencyRecordRow, (owner_user_id, operation, idempotency_key))

    async def claim_project_create_intent(
        self,
        owner_user_id: str,
        operation: str,
        idempotency_key: str,
        *,
        request_hash: str,
        project_id: str,
    ) -> IdempotencyClaim:
        """Persist a stable project ID before the one filesystem side effect."""

        async with self._sf() as session:
            claim = await self._claim_in_session(
                session,
                owner_user_id=owner_user_id,
                operation=operation,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                resource_kind="project",
                resource_id=project_id,
            )
            if claim.record.resource_id not in (None, project_id):
                await session.rollback()
                raise NdtIdempotencyConflict("Idempotency-Key points to another project.")
            if claim.claimed:
                await session.commit()
            return claim

    async def finalize_project_create_intent(
        self,
        owner_user_id: str,
        operation: str,
        idempotency_key: str,
        *,
        request_hash: str,
        project_id: str,
        project_type: str,
        metadata_schema_version: str,
        metadata_json: dict,
        status: str,
        response_json_factory: Callable[[NdtProjectProfileRow], dict],
    ) -> IdempotentWriteResult[NdtProjectProfileRow]:
        """Finish a filesystem-backed create with profile and replay in one SQL commit."""

        async with self._sf() as session:
            record = await session.get(
                NdtIdempotencyRecordRow,
                (owner_user_id, operation, idempotency_key),
                with_for_update=True,
            )
            if record is None or record.request_hash != request_hash:
                raise NdtIdempotencyConflict("Idempotency-Key does not match the original request.")
            if record.resource_id != project_id:
                raise NdtIdempotencyConflict("Idempotency-Key points to another project.")
            if record.state == "completed" and isinstance(record.response_json, dict):
                return IdempotentWriteResult("replayed", response_json=record.response_json)

            profile = await session.get(NdtProjectProfileRow, (owner_user_id, project_id))
            if profile is None:
                profile = NdtProjectProfileRow(
                    owner_user_id=owner_user_id,
                    project_id=project_id,
                    project_type=project_type,
                    metadata_schema_version=metadata_schema_version,
                    metadata_json=metadata_json,
                    status=status,
                )
                session.add(profile)
                try:
                    await session.flush()
                except IntegrityError as exc:
                    await session.rollback()
                    raise NdtRepositoryError("NDT project could not be created.") from exc
            elif profile.project_type != project_type or profile.metadata_schema_version != metadata_schema_version or profile.metadata_json != metadata_json or profile.status != status:
                await session.rollback()
                raise NdtRepositoryError("NDT project intent does not match the existing profile.")

            response_json = response_json_factory(profile)
            self._complete_in_session(
                record,
                resource_kind="project",
                resource_id=project_id,
                resource_revision=profile.revision,
                response_json=response_json,
            )
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise NdtRepositoryError("NDT project could not be finalized.") from exc
            return IdempotentWriteResult("created", row=profile, response_json=response_json)

    async def _create(self, row: T, error: str) -> T:
        async with self._sf() as session:
            session.add(row)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise NdtRepositoryError(error) from exc
            await session.refresh(row)
            return row

    async def _get_scoped(self, model: type[T], owner_user_id: str, project_id: str, id_column: str, resource_id: str) -> T | None:
        owner_column = getattr(model, "owner_user_id")
        project_column = getattr(model, "project_id")
        identifier_column = getattr(model, id_column)
        stmt = select(model).where(owner_column == owner_user_id, project_column == project_id, identifier_column == resource_id)
        async with self._sf() as session:
            return (await session.execute(stmt)).scalar_one_or_none()
