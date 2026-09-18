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

from app.ndt.models import (
    NdtAnalysisAttemptRow,
    NdtAnalysisRequestRow,
    NdtArtifactRow,
    NdtDatasetRow,
    NdtDatasetVersionRow,
    NdtDeliverableReviewRow,
    NdtDeliverableRow,
    NdtDeliverableVersionRow,
    NdtEvidenceRefRow,
    NdtIdempotencyRecordRow,
    NdtProjectProfileRow,
)

T = TypeVar("T")


class NdtRepositoryError(RuntimeError):
    """A repository constraint or input violation safe to expose as a 4xx."""


class NdtIdempotencyConflict(NdtRepositoryError):
    """The same owner/operation/key was reused with another request body."""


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
            legacy_project = apply_legacy_project()
            if metadata_json is not None:
                profile.metadata_json = metadata_json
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
        return (
            select(NdtAnalysisRequestRow, NdtAnalysisAttemptRow)
            .outerjoin(NdtAnalysisAttemptRow, NdtAnalysisAttemptRow.attempt_id == latest)
            .where(NdtAnalysisRequestRow.owner_user_id == owner_user_id, NdtAnalysisRequestRow.project_id == project_id)
        )

    @staticmethod
    def _analysis_snapshot(row: NdtAnalysisRequestRow, attempt: NdtAnalysisAttemptRow | None) -> dict:
        return {
            "analysis_id": row.analysis_id,
            "project_id": row.project_id,
            "dataset_id": row.dataset_id,
            "dataset_version": row.dataset_revision,
            "raw_sha256": row.raw_sha256,
            "recipe_id": row.recipe_id,
            "recipe_version": row.recipe_version,
            "state": row.state,
            "revision": row.revision,
            "attempt": None if attempt is None else {"attempt_id": attempt.attempt_id, "attempt_number": attempt.attempt_number, "state": attempt.state},
            "progress": None,
            "filename": row.validation_snapshot_json.get("dataset", {}).get("filename"),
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
        )
        return await self._create(row, "Evidence reference could not be registered.")

    async def get_evidence_ref(self, owner_user_id: str, project_id: str, evidence_ref_id: str) -> NdtEvidenceRefRow | None:
        return await self._get_scoped(NdtEvidenceRefRow, owner_user_id, project_id, "evidence_ref_id", evidence_ref_id)

    async def create_deliverable_idempotently(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        deliverable_type: str,
        title: str,
        content: str,
        operation: str,
        idempotency_key: str,
        request_hash: str,
        response_json_factory: Callable[[NdtDeliverableRow, NdtDeliverableVersionRow], dict],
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
                version = NdtDeliverableVersionRow(
                    deliverable_version_id=uuid4().hex,
                    owner_user_id=owner_user_id,
                    project_id=project_id,
                    deliverable_id=row.deliverable_id,
                    version_number=1,
                    content=content,
                    content_hash=content_hash(content),
                    project_facts_snapshot_json={},
                )
                session.add(version)
                await session.flush()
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
        deliverable_version_id: str,
    ) -> NdtDeliverableVersionRow | None:
        stmt = select(NdtDeliverableVersionRow).where(
            NdtDeliverableVersionRow.owner_user_id == owner_user_id,
            NdtDeliverableVersionRow.project_id == project_id,
            NdtDeliverableVersionRow.deliverable_id == deliverable_id,
            NdtDeliverableVersionRow.deliverable_version_id == deliverable_version_id,
        )
        async with self._sf() as session:
            return (await session.execute(stmt)).scalar_one_or_none()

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

    async def _update_deliverable_idempotently(
        self,
        owner_user_id: str,
        project_id: str,
        deliverable_id: str,
        *,
        expected_revision: int,
        content: str | None,
        title: str | None,
        operation: str,
        idempotency_key: str,
        request_hash: str,
        resource_kind: str,
        resource_id_factory: Callable[[NdtDeliverableRow, NdtDeliverableVersionRow], str],
        response_json_factory: Callable[[NdtDeliverableRow, NdtDeliverableVersionRow], dict],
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
            version = NdtDeliverableVersionRow(
                deliverable_version_id=uuid4().hex,
                owner_user_id=owner_user_id,
                project_id=project_id,
                deliverable_id=deliverable_id,
                version_number=next_revision,
                content=next_content,
                content_hash=content_hash(next_content),
                project_facts_snapshot_json=current.project_facts_snapshot_json,
                template_version=current.template_version,
                prompt_version=current.prompt_version,
            )
            session.add(version)
            try:
                await session.flush()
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
                response_json = response_json_factory(head, version)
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

    async def review_deliverable(self, owner: str, deliverable_id: str, *, expected_revision: int, version_id: str, expected_hash: str, findings: str, idempotency_key: str, request_hash: str) -> dict:
        async with self._sf() as session:
            claim = await self._claim_in_session(session, owner_user_id=owner, operation="ndt.deliverable.review", idempotency_key=idempotency_key, request_hash=request_hash)
            if not claim.claimed:
                if claim.record.state == "completed" and isinstance(claim.record.response_json, dict):
                    return claim.record.response_json
                raise NdtRepositoryError("Review request is still being recovered.")
            head = await session.scalar(select(NdtDeliverableRow).where(NdtDeliverableRow.owner_user_id == owner, NdtDeliverableRow.deliverable_id == deliverable_id))
            if head is None:
                raise NdtRepositoryError("Deliverable is unavailable.")
            version = await session.scalar(
                select(NdtDeliverableVersionRow).where(
                    NdtDeliverableVersionRow.owner_user_id == owner,
                    NdtDeliverableVersionRow.project_id == head.project_id,
                    NdtDeliverableVersionRow.deliverable_id == deliverable_id,
                    NdtDeliverableVersionRow.deliverable_version_id == version_id,
                )
            )
            if head.status != "draft" or head.revision != expected_revision or head.current_version_id != version_id or version is None or version.content_hash != expected_hash or content_hash(version.content) != expected_hash:
                raise NdtRepositoryError("Draft version or hash changed; reload before review.")
            now = _utcnow()
            changed = await session.execute(
                update(NdtDeliverableRow)
                .where(
                    NdtDeliverableRow.owner_user_id == owner,
                    NdtDeliverableRow.deliverable_id == deliverable_id,
                    NdtDeliverableRow.revision == expected_revision,
                    NdtDeliverableRow.current_version_id == version_id,
                    NdtDeliverableRow.status == "draft",
                )
                .values(revision=expected_revision + 1, updated_at=now)
            )
            if changed.rowcount != 1:
                raise NdtRepositoryError("Draft changed; reload before review.")
            review = NdtDeliverableReviewRow(
                review_id=uuid4().hex,
                owner_user_id=owner,
                project_id=head.project_id,
                deliverable_id=deliverable_id,
                version_id=version_id,
                revision=expected_revision + 1,
                content_hash=expected_hash,
                title=head.title,
                findings=findings,
                created_at=now,
            )
            session.add(review)
            response = self._review_json(review)
            self._complete_in_session(claim.record, resource_kind="deliverable_review", resource_id=review.review_id, resource_revision=review.revision, response_json=response)
            await session.commit()
            return response

    @staticmethod
    def _review_json(row: NdtDeliverableReviewRow) -> dict:
        return {
            "review_id": row.review_id,
            "reviewer_id": row.owner_user_id,
            "version_id": row.version_id,
            "version": row.revision,
            "content_hash": row.content_hash,
            "title": row.title,
            "findings": row.findings,
            "created_at": row.created_at.replace(tzinfo=UTC).isoformat(),
            "status": "draft",
        }

    async def list_deliverable_reviews(self, owner: str, deliverable_id: str) -> list[dict]:
        async with self._sf() as session:
            rows = await session.scalars(select(NdtDeliverableReviewRow).where(NdtDeliverableReviewRow.owner_user_id == owner, NdtDeliverableReviewRow.deliverable_id == deliverable_id).order_by(NdtDeliverableReviewRow.revision))
            return [self._review_json(row) for row in rows]

    async def update_deliverable_idempotently(
        self,
        owner_user_id: str,
        project_id: str,
        deliverable_id: str,
        *,
        expected_revision: int,
        content: str | None,
        title: str | None,
        operation: str,
        idempotency_key: str,
        request_hash: str,
        response_json_factory: Callable[[NdtDeliverableRow, NdtDeliverableVersionRow], dict],
    ) -> IdempotentWriteResult[NdtDeliverableRow]:
        return await self._update_deliverable_idempotently(
            owner_user_id,
            project_id,
            deliverable_id,
            expected_revision=expected_revision,
            content=content,
            title=title,
            operation=operation,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            resource_kind="deliverable",
            resource_id_factory=lambda row, _version: row.deliverable_id,
            response_json_factory=response_json_factory,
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
        response_json_factory: Callable[[NdtDeliverableRow, NdtDeliverableVersionRow], dict],
    ) -> IdempotentWriteResult[NdtDeliverableRow]:
        return await self._update_deliverable_idempotently(
            owner_user_id,
            project_id,
            deliverable_id,
            expected_revision=expected_revision,
            content=None,
            title=None,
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
