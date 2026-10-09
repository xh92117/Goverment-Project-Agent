"""Application-owned, expand-only memory ledger. Original payloads are immutable."""

from sqlalchemy import JSON, Boolean, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.ndt.models import NdtBase


class MemoryScopeRow(NdtBase):
    __tablename__ = "ndt_memory_scopes"
    scope_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(255), nullable=False)
    task_seq: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    index_revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    cursor_secret: Mapped[str] = mapped_column(String(64), nullable=False)
    __table_args__ = (UniqueConstraint("owner", "kind", "resource_id"),)


class MemoryTaskRow(NdtBase):
    __tablename__ = "ndt_memory_tasks"
    scope_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    logical_task_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    task_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    thread_id: Mapped[str] = mapped_column(String(255), nullable=False)
    memory_mode: Mapped[str] = mapped_column(String(32), default="ready", nullable=False)
    archive_status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    archive_required: Mapped[bool] = mapped_column(Boolean, nullable=False)
    recovery_manifest: Mapped[dict | None] = mapped_column(JSON)
    __table_args__ = (UniqueConstraint("scope_id", "task_seq"),)


class MemoryArchiveRow(NdtBase):
    __tablename__ = "ndt_memory_archives"
    batch_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    thread_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    snapshot_key: Mapped[str] = mapped_column(String(64), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    messages: Mapped[list] = mapped_column(JSON, nullable=False)
    search_text: Mapped[str] = mapped_column(Text, nullable=False)
    recorded_at: Mapped[str] = mapped_column(String(40), nullable=False)
    task_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    __table_args__ = (UniqueConstraint("scope_id", "thread_id", "snapshot_key"),)


class MemoryOutboxRow(NdtBase):
    __tablename__ = "ndt_memory_outbox"
    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    batch_id: Mapped[str] = mapped_column(String(64), nullable=False)
    delivered: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class MemoryInboxRow(NdtBase):
    __tablename__ = "ndt_memory_inbox"
    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), nullable=False)


class MemoryJobRow(NdtBase):
    __tablename__ = "ndt_memory_jobs"
    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    manifest: Mapped[dict] = mapped_column(JSON, nullable=False)
    state: Mapped[str] = mapped_column(String(24), default="pending", nullable=False, index=True)
    generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    lease_until: Mapped[str | None] = mapped_column(String(40))
    available_at: Mapped[str] = mapped_column(String(40), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    candidate: Mapped[dict | None] = mapped_column(JSON)
    reason: Mapped[str | None] = mapped_column(String(128))
    receipt: Mapped[dict | None] = mapped_column(JSON)
    usage: Mapped[list] = mapped_column(JSON, default=list, nullable=False)


class MemoryVersionRow(NdtBase):
    __tablename__ = "ndt_memory_versions"
    scope_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    memory_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    current: Mapped[bool] = mapped_column(Boolean, nullable=False, index=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    confirmation: Mapped[str] = mapped_column(String(24), nullable=False)
    tier: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source_refs: Mapped[list] = mapped_column(JSON, nullable=False)
    provenance_status: Mapped[str] = mapped_column(String(24), nullable=False)
    valid_time: Mapped[dict] = mapped_column(JSON, nullable=False)
    recorded_at: Mapped[str] = mapped_column(String(40), nullable=False)
    created_task_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    last_awake_seq: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    awake_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    change_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)


class MemoryJobBatchRow(NdtBase):
    """Fixed source manifest projection, also recording incremental dream coverage."""
    __tablename__ = "ndt_memory_job_batches"
    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(64), primary_key=True, index=True)
    scope_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)


class MemoryAttemptRow(NdtBase):
    """Indexed daily reservations; detailed usage remains on immutable job attempts."""
    __tablename__ = "ndt_memory_attempts"
    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    started_at: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    reserved: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class MemoryEventRow(NdtBase):
    __tablename__ = "ndt_memory_events"
    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    logical_task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[str] = mapped_column(String(128), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    recorded_at: Mapped[str] = mapped_column(String(40), nullable=False)
    details: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)


class MemoryDeletionRow(NdtBase):
    __tablename__ = "ndt_memory_deletions"
    owner: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    resource_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    deletion_id: Mapped[str] = mapped_column(String(64), nullable=False)
    recorded_at: Mapped[str] = mapped_column(String(40), nullable=False)
    receipt: Mapped[dict] = mapped_column(JSON, nullable=False)


class MemoryIndexRow(NdtBase):
    """Replaceable search projection; rebuilding this never writes original rows."""
    __tablename__ = "ndt_memory_index"
    scope_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    target_type: Mapped[str] = mapped_column(String(16), primary_key=True)
    target_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    search_text: Mapped[str] = mapped_column(Text, nullable=False)
