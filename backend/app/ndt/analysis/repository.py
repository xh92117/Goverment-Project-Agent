"""Transactional queue operations using the existing NDT analysis tables."""

from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import or_, select, update

from app.ndt.models import NdtAnalysisAttemptRow, NdtAnalysisRequestRow, NdtAnalysisResultRow, NdtArtifactRow, NdtIdempotencyRecordRow
from app.ndt.repositories import NdtIdempotencyConflict, NdtRepository, NdtRepositoryError
from app.ndt.software_adapters import registered_recipe_ids
from app.ndt.software_plugin import PROTOCOL


def execution_artifact_id(attempt_id: str) -> str:
    return uuid5(NAMESPACE_URL, "ndt-execution:" + attempt_id).hex


class AnalysisRepository(NdtRepository):
    @staticmethod
    def _native_tasks():
        return or_(
            NdtAnalysisRequestRow.recipe_id.in_(registered_recipe_ids()),
            NdtAnalysisRequestRow.validation_snapshot_json["plugin_protocol"].as_string() == PROTOCOL,
        )

    async def replay(self, owner: str, key: str, request_hash: str) -> dict | None:
        async with self._sf() as session:
            record = await session.get(NdtIdempotencyRecordRow, (owner, "ndt.analysis.submit", key))
            if record is None:
                return None
            if record.request_hash != request_hash:
                raise NdtIdempotencyConflict("Idempotency-Key was reused with another analysis.")
            if record.state != "completed":
                raise NdtRepositoryError("Analysis submission is still being recovered.")
            return record.response_json

    async def enqueue(self, owner: str, project: str, *, key: str, request_hash: str, request: dict, frozen: dict) -> dict:
        async with self._sf() as session:
            claim = await self._claim_in_session(session, owner_user_id=owner, operation="ndt.analysis.submit", idempotency_key=key, request_hash=request_hash)
            if not claim.claimed:
                if claim.record.state == "completed":
                    return claim.record.response_json
                raise NdtRepositoryError("Analysis submission is still being recovered.")
            await self._validate_native_project_method(session, owner, project, request["recipe_id"], request["recipe_version"], frozen.get("method_conflicts"))
            row = NdtAnalysisRequestRow(
                analysis_id=uuid4().hex,
                owner_user_id=owner,
                project_id=project,
                dataset_id=request["dataset_id"],
                dataset_revision=request["dataset_version"],
                raw_sha256=request["raw_sha256"],
                recipe_id=request["recipe_id"],
                recipe_version=request["recipe_version"],
                parameters_json=request["parameters"],
                validation_snapshot_json=frozen,
                payload_hash=request_hash,
                idempotency_key=key,
                state="queued",
                revision=1,
            )
            session.add(row)
            await session.flush()
            snapshot = self._analysis_snapshot(row, None)
            self._complete_in_session(claim.record, resource_kind="analysis", resource_id=row.analysis_id, resource_revision=1, response_json=snapshot)
            await session.commit()
            return snapshot

    async def claim_next(self, worker_id: str):
        async with self._sf() as session:
            row = await session.scalar(
                select(NdtAnalysisRequestRow)
                .where(NdtAnalysisRequestRow.state == "queued", self._native_tasks())
                .order_by(NdtAnalysisRequestRow.created_at, NdtAnalysisRequestRow.analysis_id)
                .limit(1)
            )
            if row is None:
                return None
            changed = await session.execute(
                update(NdtAnalysisRequestRow)
                .where(NdtAnalysisRequestRow.analysis_id == row.analysis_id, NdtAnalysisRequestRow.state == "queued", NdtAnalysisRequestRow.revision == row.revision)
                .values(state="running", revision=NdtAnalysisRequestRow.revision + 1, updated_at=datetime.now(UTC))
            )
            if changed.rowcount != 1:
                return None
            attempt = NdtAnalysisAttemptRow(
                attempt_id=uuid4().hex, owner_user_id=row.owner_user_id, project_id=row.project_id, analysis_id=row.analysis_id, attempt_number=1, state="running", worker_id=worker_id, started_at=datetime.now(UTC)
            )
            session.add(attempt)
            await session.commit()
            return row, attempt

    async def recover_interrupted(self):
        # Called only after acquiring this machine's exclusive worker file lock.
        # On Linux the dedicated worker container owns the vendor process;
        # container termination clears its process group before another claim.
        async with self._sf() as session:
            rows = (
                await session.scalars(
                    select(NdtAnalysisRequestRow).where(
                        self._native_tasks(),
                        NdtAnalysisRequestRow.state.in_(("running", "cancel_requested")),
                    )
                )
            ).all()
            for row in rows:
                row.state = "needs_attention"
                row.revision += 1
                row.updated_at = datetime.now(UTC)
                await session.execute(
                    update(NdtAnalysisAttemptRow).where(NdtAnalysisAttemptRow.analysis_id == row.analysis_id, NdtAnalysisAttemptRow.state == "running").values(state="interrupted", finished_at=datetime.now(UTC), updated_at=datetime.now(UTC))
                )
            await session.commit()

    async def finish(self, request, attempt, *, outcome: str, artifact: dict | None, execution: dict, image_artifacts: list[dict] | None = None):
        async with self._sf() as session:
            row = await session.get(NdtAnalysisRequestRow, request.analysis_id)
            current = await session.get(NdtAnalysisAttemptRow, attempt.attempt_id)
            if row is None or current is None or current.worker_id != attempt.worker_id or current.state != "running" or row.state not in {"running", "cancel_requested"}:
                raise NdtRepositoryError("Execution no longer owns this attempt.")
            was = row.state
            if was == "cancel_requested" and outcome != "needs_attention":
                outcome = "cancelled"
            changed = await session.execute(
                update(NdtAnalysisRequestRow)
                .where(NdtAnalysisRequestRow.analysis_id == row.analysis_id, NdtAnalysisRequestRow.state == was, NdtAnalysisRequestRow.revision == row.revision)
                .values(state=outcome, revision=NdtAnalysisRequestRow.revision + 1, updated_at=datetime.now(UTC))
            )
            if changed.rowcount != 1:
                raise NdtRepositoryError("Analysis state changed during result acceptance.")
            current.state = outcome
            current.finished_at = datetime.now(UTC)
            current.updated_at = datetime.now(UTC)
            if artifact:
                stored = NdtArtifactRow(
                    artifact_id=execution_artifact_id(attempt.attempt_id),
                    owner_user_id=row.owner_user_id,
                    project_id=row.project_id,
                    purpose="analysis_execution",
                    artifact_schema_version="ndt-native-execution-v1",
                    mime_type="application/json",
                    state="ready",
                    **artifact,
                )
                session.add(stored)
                await session.flush()
                if outcome == "succeeded":
                    session.add_all(
                        NdtArtifactRow(
                            owner_user_id=row.owner_user_id,
                            project_id=row.project_id,
                            artifact_schema_version="ndt-native-image-v1",
                            state="ready",
                            **image,
                        )
                        for image in image_artifacts or []
                    )
                    session.add(
                        NdtAnalysisResultRow(
                            result_id=uuid4().hex,
                            owner_user_id=row.owner_user_id,
                            project_id=row.project_id,
                            analysis_id=row.analysis_id,
                            attempt_id=attempt.attempt_id,
                            output_artifact_id=stored.artifact_id,
                            output_sha256=stored.sha256,
                            metrics_json=execution["vendor_result"] if not image_artifacts else {},
                            warnings_json=execution["warnings"],
                            provenance_json=row.validation_snapshot_json,
                            result_schema_version="ndt-vendor-images-v1" if image_artifacts else "ndt-vendor-json-v1",
                            recipe_version=row.recipe_version,
                            adapter_version=execution["adapter_version"],
                            environment_json={"binary_sha256": execution["binary_sha256"], "platform": execution["platform"]},
                            result_hash=stored.sha256,
                            accepted_at=datetime.now(UTC),
                        )
                    )
            elif outcome == "succeeded":
                raise NdtRepositoryError("Successful execution requires an immutable output artifact.")
            await session.commit()

    async def accepted_result(self, owner: str, project: str, analysis: str):
        return await self._get_scoped(NdtAnalysisResultRow, owner, project, "analysis_id", analysis)
