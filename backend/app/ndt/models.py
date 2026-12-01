"""NDT-owned SQLAlchemy metadata for the Phase 1 domain foundation.

This module deliberately owns a metadata registry separate from
``deerflow.persistence.Base``.  The harness must remain able to start without
knowing that the optional NDT application domain exists, while the NDT
migration entry point can create only the tables declared here.

Rows use opaque globally generated IDs for convenience, but every domain
relationship also carries ``owner_user_id`` and ``project_id``.  Composite
foreign keys make an accidental cross-owner or cross-project reference
impossible at the database boundary when foreign keys are enabled.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, ForeignKeyConstraint, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utcnow() -> datetime:
    return datetime.now(UTC)


class NdtBase(DeclarativeBase):
    """Metadata owned by the NDT application, never by Harness bootstrap."""


class NdtSchemaRevisionRow(NdtBase):
    """Small independent migration ledger; it does not share Alembic state."""

    __tablename__ = "ndt_schema_revisions"

    revision: Mapped[str] = mapped_column(String(64), primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class NdtProjectProfileRow(NdtBase):
    """Validated NDT metadata attached to an existing owner-scoped Project."""

    __tablename__ = "ndt_project_profiles"

    owner_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    project_type: Mapped[str] = mapped_column(String(80), nullable=False)
    metadata_schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class NdtArtifactRow(NdtBase):
    """Controlled-storage artifact identity; ``storage_key`` is never a URL."""

    __tablename__ = "ndt_artifacts"

    artifact_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    purpose: Mapped[str] = mapped_column(String(64), nullable=False)
    artifact_schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(255), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="reserved")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id"],
            ["ndt_project_profiles.owner_user_id", "ndt_project_profiles.project_id"],
            ondelete="RESTRICT",
            name="fk_ndt_artifacts_project",
        ),
        UniqueConstraint("owner_user_id", "project_id", "artifact_id", name="uq_ndt_artifacts_owner_project_id"),
        Index("ix_ndt_artifacts_owner_project", "owner_user_id", "project_id"),
        Index("ix_ndt_artifacts_owner_sha256", "owner_user_id", "sha256"),
    )


class NdtDatasetRow(NdtBase):
    """An analytical input whose raw artifact and metadata remain immutable."""

    __tablename__ = "ndt_datasets"

    dataset_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    raw_artifact_id: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_format: Mapped[str] = mapped_column(String(80), nullable=False)
    source_method: Mapped[str | None] = mapped_column(String(128))
    dataset_schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    validation_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    validation_status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id"],
            ["ndt_project_profiles.owner_user_id", "ndt_project_profiles.project_id"],
            ondelete="RESTRICT",
            name="fk_ndt_datasets_project",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "raw_artifact_id"],
            ["ndt_artifacts.owner_user_id", "ndt_artifacts.project_id", "ndt_artifacts.artifact_id"],
            ondelete="RESTRICT",
            name="fk_ndt_datasets_raw_artifact",
        ),
        UniqueConstraint("owner_user_id", "project_id", "dataset_id", name="uq_ndt_datasets_owner_project_id"),
        Index("ix_ndt_datasets_owner_project", "owner_user_id", "project_id"),
    )


class NdtDatasetVersionRow(NdtBase):
    """Append-only Dataset metadata/validation response, pinned by revision."""

    __tablename__ = "ndt_dataset_versions"

    owner_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    dataset_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "dataset_id"],
            ["ndt_datasets.owner_user_id", "ndt_datasets.project_id", "ndt_datasets.dataset_id"],
            ondelete="RESTRICT",
            name="fk_ndt_dataset_versions_dataset",
        ),
    )


class NdtDemoResultRow(NdtBase):
    """Immutable teaching calculation, separate from SDK and published results."""

    __tablename__ = "ndt_demo_results"

    result_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    dataset_id: Mapped[str] = mapped_column(String(64), nullable=False)
    dataset_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_plan_version_id: Mapped[str | None] = mapped_column(String(64))
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "dataset_id", "dataset_version"],
            ["ndt_dataset_versions.owner_user_id", "ndt_dataset_versions.project_id", "ndt_dataset_versions.dataset_id", "ndt_dataset_versions.revision"],
            ondelete="RESTRICT",
            name="fk_ndt_demo_results_dataset_version",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "source_plan_version_id"],
            ["ndt_deliverable_versions.owner_user_id", "ndt_deliverable_versions.project_id", "ndt_deliverable_versions.deliverable_version_id"],
            ondelete="RESTRICT",
            name="fk_ndt_demo_results_plan_version",
        ),
        UniqueConstraint("owner_user_id", "project_id", "result_id", name="uq_ndt_demo_results_owner_project_id"),
        Index("ix_ndt_demo_results_owner_project_created", "owner_user_id", "project_id", "created_at"),
    )


class NdtAnalysisRequestRow(NdtBase):
    """The sole durable analysis task record; worker execution comes later."""

    __tablename__ = "ndt_analysis_requests"

    analysis_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    dataset_id: Mapped[str] = mapped_column(String(64), nullable=False)
    dataset_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    recipe_id: Mapped[str] = mapped_column(String(128), nullable=False)
    recipe_version: Mapped[str] = mapped_column(String(64), nullable=False)
    parameters_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    validation_snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(255))
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "dataset_id"],
            ["ndt_datasets.owner_user_id", "ndt_datasets.project_id", "ndt_datasets.dataset_id"],
            ondelete="RESTRICT",
            name="fk_ndt_analysis_requests_dataset",
        ),
        UniqueConstraint("owner_user_id", "project_id", "analysis_id", name="uq_ndt_analysis_requests_owner_project_id"),
        Index("ix_ndt_analysis_requests_owner_project_state", "owner_user_id", "project_id", "state"),
    )


class NdtAnalysisAttemptRow(NdtBase):
    """A bounded execution attempt belonging to one analysis request."""

    __tablename__ = "ndt_analysis_attempts"

    attempt_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    analysis_id: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    worker_id: Mapped[str | None] = mapped_column(String(128))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "analysis_id"],
            ["ndt_analysis_requests.owner_user_id", "ndt_analysis_requests.project_id", "ndt_analysis_requests.analysis_id"],
            ondelete="RESTRICT",
            name="fk_ndt_analysis_attempts_analysis",
        ),
        UniqueConstraint("owner_user_id", "project_id", "attempt_id", name="uq_ndt_analysis_attempts_owner_project_id"),
        UniqueConstraint(
            "owner_user_id",
            "project_id",
            "analysis_id",
            "attempt_id",
            name="uq_ndt_analysis_attempts_owner_project_analysis_id",
        ),
        UniqueConstraint(
            "owner_user_id",
            "project_id",
            "analysis_id",
            "attempt_number",
            name="uq_ndt_analysis_attempts_number",
        ),
        Index("ix_ndt_analysis_attempts_owner_analysis", "owner_user_id", "project_id", "analysis_id"),
    )


class NdtAnalysisResultRow(NdtBase):
    """The single accepted result for an analysis request, never a mutable blob."""

    __tablename__ = "ndt_analysis_results"

    result_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    analysis_id: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt_id: Mapped[str | None] = mapped_column(String(64))
    output_artifact_id: Mapped[str | None] = mapped_column(String(64))
    output_sha256: Mapped[str | None] = mapped_column(String(64))
    metrics_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    warnings_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    provenance_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    result_schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    recipe_version: Mapped[str] = mapped_column(String(64), nullable=False)
    adapter_version: Mapped[str | None] = mapped_column(String(128))
    environment_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    result_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "analysis_id"],
            ["ndt_analysis_requests.owner_user_id", "ndt_analysis_requests.project_id", "ndt_analysis_requests.analysis_id"],
            ondelete="RESTRICT",
            name="fk_ndt_analysis_results_analysis",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "analysis_id", "attempt_id"],
            [
                "ndt_analysis_attempts.owner_user_id",
                "ndt_analysis_attempts.project_id",
                "ndt_analysis_attempts.analysis_id",
                "ndt_analysis_attempts.attempt_id",
            ],
            ondelete="RESTRICT",
            name="fk_ndt_analysis_results_attempt",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "output_artifact_id"],
            ["ndt_artifacts.owner_user_id", "ndt_artifacts.project_id", "ndt_artifacts.artifact_id"],
            ondelete="RESTRICT",
            name="fk_ndt_analysis_results_output_artifact",
        ),
        UniqueConstraint("owner_user_id", "project_id", "result_id", name="uq_ndt_analysis_results_owner_project_id"),
        UniqueConstraint("owner_user_id", "project_id", "analysis_id", name="uq_ndt_analysis_results_analysis"),
        UniqueConstraint("owner_user_id", "project_id", "attempt_id", name="uq_ndt_analysis_results_attempt"),
        Index("ix_ndt_analysis_results_owner_analysis", "owner_user_id", "project_id", "analysis_id"),
    )


class NdtPublishedAnalysisResultRow(NdtBase):
    """An immutable accepted SDK result explicitly published to a project."""

    __tablename__ = "ndt_published_analysis_results"

    published_result_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    source_project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    source_analysis_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source_result_id: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    source_result_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id"],
            ["ndt_project_profiles.owner_user_id", "ndt_project_profiles.project_id"],
            ondelete="RESTRICT",
            name="fk_ndt_published_results_project",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "source_project_id", "source_result_id"],
            ["ndt_analysis_results.owner_user_id", "ndt_analysis_results.project_id", "ndt_analysis_results.result_id"],
            ondelete="RESTRICT",
            name="fk_ndt_published_results_source",
        ),
        UniqueConstraint("owner_user_id", "project_id", "published_result_id", name="uq_ndt_published_results_owner_project_id"),
        UniqueConstraint("owner_user_id", "project_id", "source_result_id", name="uq_ndt_published_results_source_project"),
        Index("ix_ndt_published_results_owner_project", "owner_user_id", "project_id", "published_at"),
    )


class NdtEvidenceRefRow(NdtBase):
    """An immutable evidence snapshot reference; retrieval/indexing is later work."""

    __tablename__ = "ndt_evidence_refs"

    evidence_ref_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    standard_code: Mapped[str | None] = mapped_column(String(128))
    standard_version: Mapped[str | None] = mapped_column(String(128))
    clause_locator: Mapped[str | None] = mapped_column(String(512))
    source_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    index_generation: Mapped[str | None] = mapped_column(String(128))
    retrieved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    access_policy: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    evidence_schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id"],
            ["ndt_project_profiles.owner_user_id", "ndt_project_profiles.project_id"],
            ondelete="RESTRICT",
            name="fk_ndt_evidence_refs_project",
        ),
        UniqueConstraint("owner_user_id", "project_id", "evidence_ref_id", name="uq_ndt_evidence_refs_owner_project_id"),
        Index("ix_ndt_evidence_refs_owner_project", "owner_user_id", "project_id"),
    )


class NdtDeliverableRow(NdtBase):
    """Mutable deliverable head; its actual contents live in immutable versions."""

    __tablename__ = "ndt_deliverables"

    deliverable_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    deliverable_type: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    current_version_id: Mapped[str | None] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id"],
            ["ndt_project_profiles.owner_user_id", "ndt_project_profiles.project_id"],
            ondelete="RESTRICT",
            name="fk_ndt_deliverables_project",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "deliverable_id", "current_version_id"],
            [
                "ndt_deliverable_versions.owner_user_id",
                "ndt_deliverable_versions.project_id",
                "ndt_deliverable_versions.deliverable_id",
                "ndt_deliverable_versions.deliverable_version_id",
            ],
            ondelete="RESTRICT",
            name="fk_ndt_deliverables_current_version",
        ),
        UniqueConstraint("owner_user_id", "project_id", "deliverable_id", name="uq_ndt_deliverables_owner_project_id"),
        Index("ix_ndt_deliverables_owner_project", "owner_user_id", "project_id"),
    )


class NdtDocumentPreviewRow(NdtBase):
    """Accepted report preview and its optional confirmed save receipt."""

    __tablename__ = "ndt_document_previews"
    preview_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    thread_id: Mapped[str] = mapped_column(String(255), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    references_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    saved_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id"],
            ["ndt_project_profiles.owner_user_id", "ndt_project_profiles.project_id"],
            ondelete="RESTRICT",
            name="fk_ndt_document_previews_project",
        ),
        Index("ix_ndt_document_previews_scope", "owner_user_id", "project_id", "thread_id"),
    )


class NdtDeliverableVersionRow(NdtBase):
    """Immutable content and fact snapshot for a deliverable revision."""

    __tablename__ = "ndt_deliverable_versions"

    deliverable_version_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    deliverable_id: Mapped[str] = mapped_column(String(64), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    project_facts_snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    template_version: Mapped[str | None] = mapped_column(String(128))
    prompt_version: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "deliverable_id"],
            ["ndt_deliverables.owner_user_id", "ndt_deliverables.project_id", "ndt_deliverables.deliverable_id"],
            ondelete="RESTRICT",
            name="fk_ndt_deliverable_versions_deliverable",
        ),
        UniqueConstraint(
            "owner_user_id",
            "project_id",
            "deliverable_version_id",
            name="uq_ndt_deliverable_versions_owner_project_id",
        ),
        UniqueConstraint(
            "owner_user_id",
            "project_id",
            "deliverable_id",
            "deliverable_version_id",
            name="uq_ndt_deliverable_versions_owner_project_deliverable_id",
        ),
        UniqueConstraint(
            "owner_user_id",
            "project_id",
            "deliverable_id",
            "version_number",
            name="uq_ndt_deliverable_versions_number",
        ),
        Index("ix_ndt_deliverable_versions_owner_deliverable", "owner_user_id", "project_id", "deliverable_id"),
    )


class NdtDeliverableVersionPlanRow(NdtBase):
    """A report version pins one immutable source plan version."""

    __tablename__ = "ndt_deliverable_version_plans"

    owner_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    deliverable_version_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_plan_version_id: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "deliverable_version_id"],
            ["ndt_deliverable_versions.owner_user_id", "ndt_deliverable_versions.project_id", "ndt_deliverable_versions.deliverable_version_id"],
            ondelete="RESTRICT",
            name="fk_ndt_report_version_plan_report",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "source_plan_version_id"],
            ["ndt_deliverable_versions.owner_user_id", "ndt_deliverable_versions.project_id", "ndt_deliverable_versions.deliverable_version_id"],
            ondelete="RESTRICT",
            name="fk_ndt_report_version_plan_source",
        ),
        Index("ix_ndt_report_version_plan_source", "owner_user_id", "project_id", "source_plan_version_id"),
    )


class NdtDeliverableVersionEvidenceRefRow(NdtBase):
    """Evidence references pinned by one immutable deliverable version."""

    __tablename__ = "ndt_deliverable_version_evidence_refs"

    owner_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    deliverable_version_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    evidence_ref_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "deliverable_version_id"],
            [
                "ndt_deliverable_versions.owner_user_id",
                "ndt_deliverable_versions.project_id",
                "ndt_deliverable_versions.deliverable_version_id",
            ],
            ondelete="RESTRICT",
            name="fk_ndt_deliverable_version_evidence_version",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "evidence_ref_id"],
            ["ndt_evidence_refs.owner_user_id", "ndt_evidence_refs.project_id", "ndt_evidence_refs.evidence_ref_id"],
            ondelete="RESTRICT",
            name="fk_ndt_deliverable_version_evidence_evidence",
        ),
        UniqueConstraint(
            "owner_user_id",
            "project_id",
            "deliverable_version_id",
            "ordinal",
            name="uq_ndt_deliverable_version_evidence_ordinal",
        ),
    )


class NdtDeliverableVersionAnalysisResultRow(NdtBase):
    """Accepted analysis results pinned by one immutable deliverable version."""

    __tablename__ = "ndt_deliverable_version_analysis_results"

    owner_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    deliverable_version_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    result_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "deliverable_version_id"],
            [
                "ndt_deliverable_versions.owner_user_id",
                "ndt_deliverable_versions.project_id",
                "ndt_deliverable_versions.deliverable_version_id",
            ],
            ondelete="RESTRICT",
            name="fk_ndt_deliverable_version_result_version",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "result_id"],
            ["ndt_analysis_results.owner_user_id", "ndt_analysis_results.project_id", "ndt_analysis_results.result_id"],
            ondelete="RESTRICT",
            name="fk_ndt_deliverable_version_result_result",
        ),
        UniqueConstraint(
            "owner_user_id",
            "project_id",
            "deliverable_version_id",
            "ordinal",
            name="uq_ndt_deliverable_version_result_ordinal",
        ),
    )


class NdtDeliverableVersionPublishedResultRow(NdtBase):
    """Confirmed project result snapshots imported by a deliverable version."""

    __tablename__ = "ndt_deliverable_version_published_results"

    owner_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    deliverable_version_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    published_result_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "deliverable_version_id"],
            [
                "ndt_deliverable_versions.owner_user_id",
                "ndt_deliverable_versions.project_id",
                "ndt_deliverable_versions.deliverable_version_id",
            ],
            ondelete="RESTRICT",
            name="fk_ndt_deliverable_version_published_version",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "published_result_id"],
            [
                "ndt_published_analysis_results.owner_user_id",
                "ndt_published_analysis_results.project_id",
                "ndt_published_analysis_results.published_result_id",
            ],
            ondelete="RESTRICT",
            name="fk_ndt_deliverable_version_published_result",
        ),
        UniqueConstraint(
            "owner_user_id",
            "project_id",
            "deliverable_version_id",
            "ordinal",
            name="uq_ndt_deliverable_version_published_ordinal",
        ),
    )


class NdtDeliverableVersionArtifactRow(NdtBase):
    """Artifacts pinned by one immutable deliverable version."""

    __tablename__ = "ndt_deliverable_version_artifacts"

    owner_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    deliverable_version_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    artifact_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    relation: Mapped[str] = mapped_column(String(64), nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "deliverable_version_id"],
            [
                "ndt_deliverable_versions.owner_user_id",
                "ndt_deliverable_versions.project_id",
                "ndt_deliverable_versions.deliverable_version_id",
            ],
            ondelete="RESTRICT",
            name="fk_ndt_deliverable_version_artifact_version",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "artifact_id"],
            ["ndt_artifacts.owner_user_id", "ndt_artifacts.project_id", "ndt_artifacts.artifact_id"],
            ondelete="RESTRICT",
            name="fk_ndt_deliverable_version_artifact_artifact",
        ),
        UniqueConstraint(
            "owner_user_id",
            "project_id",
            "deliverable_version_id",
            "relation",
            "ordinal",
            name="uq_ndt_deliverable_version_artifact_ordinal",
        ),
    )


class NdtDeliverableReviewRow(NdtBase):
    """Append-only owner review of an exact draft snapshot, never approval."""

    __tablename__ = "ndt_deliverable_reviews"
    review_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    deliverable_id: Mapped[str] = mapped_column(String(64), nullable=False)
    version_id: Mapped[str] = mapped_column(String(64), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    findings: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id", "project_id", "deliverable_id", "version_id"],
            ["ndt_deliverable_versions.owner_user_id", "ndt_deliverable_versions.project_id", "ndt_deliverable_versions.deliverable_id", "ndt_deliverable_versions.deliverable_version_id"],
            ondelete="RESTRICT",
        ),
        Index("ix_ndt_review_scope", "owner_user_id", "project_id", "deliverable_id"),
    )


class NdtAgentThreadRow(NdtBase):
    """Immutable project binding for an authenticated NDT conversation."""

    __tablename__ = "ndt_agent_threads"
    owner_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    __table_args__ = (
        ForeignKeyConstraint(["owner_user_id", "project_id"], ["ndt_project_profiles.owner_user_id", "ndt_project_profiles.project_id"], ondelete="RESTRICT"),
        UniqueConstraint("owner_user_id", "project_id", "thread_id", name="uq_ndt_agent_thread_scope"),
    )


class NdtExecutionPlanRow(NdtBase):
    """Durable bounded plan state; stores deliveries and receipts, never hidden reasoning."""

    __tablename__ = "ndt_execution_plans"

    @classmethod
    def visible_to(cls, *, owner, project_id, thread_id):
        scope = (cls.owner_user_id == owner, cls.project_id == project_id)
        return scope if project_id else (*scope, cls.thread_id == thread_id)

    plan_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    thread_id: Mapped[str] = mapped_column(String(255), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="running")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    definition_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    results_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    __table_args__ = (
        Index("ix_ndt_execution_plan_scope", "owner_user_id", "thread_id", "project_id", "updated_at"),
    )


class NdtExecutionSnapshotRow(NdtBase):
    """Private resumable runtime state; never project material or user supplied."""

    __tablename__ = "ndt_execution_snapshots"
    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    thread_id: Mapped[str] = mapped_column(String(255), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="running")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    config_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    runtime_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    __table_args__ = (Index("ix_ndt_execution_snapshot_scope", "owner_user_id", "thread_id", "state"),)


class NdtResearchContentRow(NdtBase):
    """Immutable private source bodies; runtime snapshots retain scoped hashes."""

    __tablename__ = "ndt_research_contents"
    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    content_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    thread_id: Mapped[str] = mapped_column(String(255), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    content: Mapped[str] = mapped_column(Text, nullable=False)


class NdtApprovalRow(NdtBase):
    """An immutable proposal with one atomic user decision and bounded grant."""

    __tablename__ = "ndt_execution_approvals"
    approval_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    thread_id: Mapped[str] = mapped_column(String(255), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    phase_id: Mapped[str] = mapped_column(String(64), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    proposal_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    decision_json: Mapped[dict | None] = mapped_column(JSON)
    grant_json: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    __table_args__ = (Index("ix_ndt_execution_approval_scope", "owner_user_id", "thread_id", "run_id", "state"),)


class NdtToolExecutionRow(NdtBase):
    """Stable invocation receipts prevent replaying completed or uncertain effects."""

    __tablename__ = "ndt_tool_executions"
    call_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    thread_id: Mapped[str] = mapped_column(String(255), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    phase_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    arguments_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    response_json: Mapped[dict | None] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    __table_args__ = (Index("ix_ndt_tool_execution_scope", "owner_user_id", "thread_id", "run_id", "phase_id"),)


class NdtActionRow(NdtBase):
    """Operational trace only: no messages, source text or hidden reasoning."""

    __tablename__ = "ndt_agent_actions"
    action_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    thread_id: Mapped[str] = mapped_column(String(255), nullable=False)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    tool_version: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(64), nullable=False)
    references: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    error_code: Mapped[str | None] = mapped_column(String(64))
    elapsed_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    __table_args__ = (
        Index("ix_ndt_action_scope", "owner_user_id", "project_id", "thread_id"),
        ForeignKeyConstraint(["owner_user_id", "project_id", "thread_id"], ["ndt_agent_threads.owner_user_id", "ndt_agent_threads.project_id", "ndt_agent_threads.thread_id"], ondelete="RESTRICT"),
    )


class NdtIdempotencyRecordRow(NdtBase):
    """Owner-scoped mutation replay record; the key is not globally reusable."""

    __tablename__ = "ndt_idempotency_records"

    owner_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    operation: Mapped[str] = mapped_column(String(128), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    resource_kind: Mapped[str | None] = mapped_column(String(64))
    resource_id: Mapped[str | None] = mapped_column(String(255))
    resource_revision: Mapped[int | None] = mapped_column(Integer)
    response_json: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (Index("ix_ndt_idempotency_owner_resource", "owner_user_id", "resource_kind", "resource_id"),)


__all__ = [
    "NdtAnalysisAttemptRow",
    "NdtAnalysisRequestRow",
    "NdtAnalysisResultRow",
    "NdtArtifactRow",
    "NdtBase",
    "NdtDatasetRow",
    "NdtDatasetVersionRow",
    "NdtDeliverableRow",
    "NdtDeliverableVersionAnalysisResultRow",
    "NdtDeliverableVersionArtifactRow",
    "NdtDeliverableVersionEvidenceRefRow",
    "NdtDeliverableVersionPlanRow",
    "NdtDeliverableVersionPublishedResultRow",
    "NdtDeliverableVersionRow",
    "NdtEvidenceRefRow",
    "NdtExecutionPlanRow",
    "NdtExecutionSnapshotRow",
    "NdtResearchContentRow",
    "NdtApprovalRow",
    "NdtToolExecutionRow",
    "NdtIdempotencyRecordRow",
    "NdtProjectProfileRow",
    "NdtPublishedAnalysisResultRow",
    "NdtSchemaRevisionRow",
]


class NdtDeletedResourceRow(NdtBase):
    """Owner-scoped tombstones retain immutable versions and audit evidence."""
    __tablename__ = "ndt_deleted_resources"
    owner_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    resource_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    deleted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
