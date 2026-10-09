"""One authorization boundary for durable archives, versions, recall and maintenance."""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import re
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.ndt.memory.contracts import GetMemoryRequest, SearchRequest
from app.ndt.memory.models import (
    MemoryArchiveRow,
    MemoryAttemptRow,
    MemoryDeletionRow,
    MemoryEventRow,
    MemoryInboxRow,
    MemoryIndexRow,
    MemoryJobBatchRow,
    MemoryJobRow,
    MemoryOutboxRow,
    MemoryScopeRow,
    MemoryTaskRow,
    MemoryVersionRow,
)
from app.ndt.models import NdtAgentThreadRow, NdtDeletedResourceRow, NdtProjectProfileRow
from deerflow.config.memory_config import user_memory_config
from deerflow.persistence.thread_meta.model import ThreadMetaRow


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def text_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def iso(value):
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC).isoformat()


async def db_now(session):
    return (await session.scalar(select(func.current_timestamp()))).replace(tzinfo=UTC)


def tokens(value):
    from deerflow.agents.memory.prompt import _count_tokens
    return _count_tokens(canonical(value))


class MemoryError(RuntimeError):
    def __init__(self, code, *, retryable=False):
        self.code, self.retryable = code, retryable
        super().__init__(code)


class MemoryAccessPolicy:
    """The owner is supplied by the authenticated application, never by a tool."""

    def __init__(self, owner, project_id, thread_id):
        if not owner or not thread_id or not isinstance(project_id, str):
            raise ValueError("Memory requires explicit owner, project or standalone thread")
        self.owner, self.project_id, self.thread_id = owner, project_id, thread_id
        self.kind = "project" if project_id else "thread"
        self.resource_id = project_id or thread_id
        self.scope_id = digest([owner, self.kind, self.resource_id])

    async def check(self, session, *, thread=True):
        for kind, resource in ((self.kind, self.resource_id), ("thread", self.thread_id)):
            if await session.get(MemoryDeletionRow, (self.owner, kind, resource)):
                raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
        if self.project_id:
            project = await session.get(NdtProjectProfileRow, (self.owner, self.project_id))
            if project is None or await session.get(NdtDeletedResourceRow, (self.owner, "project", self.project_id)):
                raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
        if thread:
            row = await session.get(ThreadMetaRow, self.thread_id)
            if row is None or row.user_id != self.owner:
                raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
            binding = await session.get(NdtAgentThreadRow, (self.owner, self.thread_id))
            saved = row.metadata_json or {}
            project_id = binding.project_id if binding else saved.get("project_id", "")
            if project_id != self.project_id:
                raise MemoryError("NOT_FOUND_OR_FORBIDDEN")

    async def sources(self, session, refs):
        for ref in refs:
            if "batch_id" not in ref:
                if ref.get("status") != "readable":
                    raise MemoryError("SOURCE_UNREADABLE")
                # Legacy provenance refers to the verified old JSON collection,
                # never to a reconstructed original conversation.
                import asyncio

                from deerflow.agents.memory.project import get_project_memory_storage

                source_hash = ref.get("source_version", "")
                if not self.project_id or not re.fullmatch(r"[a-f0-9]{64}", source_hash):
                    raise MemoryError("SOURCE_UNREADABLE")
                path = get_project_memory_storage().file_path(self.project_id, user_id=self.owner)
                backup = path.with_name("memory.pre-engineering." + source_hash + ".json")
                def readable():
                    try:
                        return not path.with_name("memory.deleted").exists() and hashlib.sha256(backup.read_bytes()).hexdigest() == source_hash
                    except OSError:
                        return False
                if not await asyncio.to_thread(readable):
                    raise MemoryError("SOURCE_UNREADABLE")
                continue
            batch = await session.get(MemoryArchiveRow, ref["batch_id"])
            if batch is None or batch.scope_id != self.scope_id or batch.deleted:
                raise MemoryError("SOURCE_UNREADABLE")
            if batch.content_hash != ref.get("content_hash") or digest(batch.messages) != batch.content_hash:
                raise MemoryError("SOURCE_STALE")
            if await session.get(MemoryDeletionRow, (self.owner, "thread", batch.thread_id)):
                raise MemoryError("SOURCE_UNREADABLE")


def archive_payload(messages):
    """Copy permitted visible text only; tool bodies remain in controlled source services."""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from deerflow.agents.middlewares.dynamic_context_middleware import is_dynamic_context_reminder

    result = []
    def redact(value):
        return re.sub(r"(?i)(bearer\s+|(?:api[_-]?key|password|token)\s*[:=]\s*)[\w./+\-=]{8,}", r"\1[redacted]", value)

    for message in messages:
        if is_dynamic_context_reminder(message) or getattr(message, "name", None) == "summary":
            continue
        if getattr(message, "additional_kwargs", {}).get("hide_from_ui"):
            continue
        if not isinstance(message, (HumanMessage, AIMessage, ToolMessage)):
            continue
        content = message.content
        if isinstance(content, list):
            content = [{"type": "text", "text": redact(block["text"])} for block in content
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)]
        metadata = {}
        if isinstance(message, ToolMessage):
            # No copied licensed clauses, file bodies or external credentials.
            content = None
            metadata = {"tool_call_id": message.tool_call_id, "name": message.name, "payload_kind": "controlled_result_reference"}
            try:
                receipt = json.loads(message.content) if isinstance(message.content, str) else {}
            except (ValueError, TypeError):
                receipt = {}
            for key in ("action_id", "request_id", "api_version", "ok", "state", "error_code"):
                if isinstance(receipt.get(key), (str, bool)):
                    metadata[key] = receipt[key]
        elif isinstance(message, AIMessage) and message.tool_calls:
            metadata["tool_calls"] = [{"id": call.get("id"), "name": call.get("name")} for call in message.tool_calls]
        if isinstance(content, str):
            content = redact(content)
        message_id = str(message.id or digest([getattr(message, "type", ""), content, metadata]))
        if len(message_id) > 128:
            message_id = digest(message_id)
        result.append({"message_id": message_id, "role": "user" if isinstance(message, HumanMessage) else "tool" if isinstance(message, ToolMessage) else "assistant", "content": copy.deepcopy(content), "metadata": metadata})
    return result


class MemoryService:
    def __init__(self, factory, *, owner, project_id, thread_id, config, actor="lead"):
        self.sf, self.config, self.actor = factory, config, actor
        self.policy = MemoryAccessPolicy(owner, project_id, thread_id)
        self.scope_id = self.policy.scope_id
        self.logical_task_id = None
        self.task_seq = 0

    def preferences(self):
        return user_memory_config(self.config, self.policy.owner)

    async def context_epoch(self):
        async with self.transaction() as (_, scope):
            return scope.epoch

    async def existing_context(self):
        async with self.sf() as session:
            await self.policy.check(session)
            scope = await session.get(MemoryScopeRow, self.scope_id)
            return (scope.epoch, scope.task_seq) if scope and not scope.deleted else None

    async def initialize(self):
        async with self.sf() as session:
            await self.policy.check(session)
            row = await session.get(MemoryScopeRow, self.scope_id)
            if row is None:
                session.add(MemoryScopeRow(scope_id=self.scope_id, owner=self.policy.owner, kind=self.policy.kind,
                    resource_id=self.policy.resource_id, cursor_secret=secrets.token_hex(32)))
                try:
                    await session.commit()
                except IntegrityError:
                    await session.rollback()
                    if await session.get(MemoryScopeRow, self.scope_id) is None:
                        raise

    @asynccontextmanager
    async def transaction(self, *, writing=False):
        async with self.sf() as session:
            # A no-op write serializes a scope before any reads on SQLite and
            # acquires a row lock on PostgreSQL. No model/network work in here.
            if writing:
                await session.execute(update(MemoryScopeRow).where(MemoryScopeRow.scope_id == self.scope_id).values(epoch=MemoryScopeRow.epoch))
            await self.policy.check(session)
            scope = await session.get(MemoryScopeRow, self.scope_id)
            if scope is None or scope.deleted:
                raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
            yield session, scope
            if writing:
                await session.commit()

    async def begin_task(self, logical_task_id, *, archive_required):
        if not isinstance(logical_task_id, str) or not logical_task_id or len(logical_task_id) > 128:
            raise MemoryError("INVALID_ARGUMENT")
        await self.initialize()
        async with self.transaction(writing=True) as (session, scope):
            row = await session.get(MemoryTaskRow, (self.scope_id, logical_task_id))
            if row is None:
                scope.task_seq += 1
                row = MemoryTaskRow(scope_id=self.scope_id, logical_task_id=logical_task_id, task_seq=scope.task_seq,
                    thread_id=self.policy.thread_id, archive_required=archive_required,
                    memory_mode="ready" if archive_required else "disabled", archive_status="pending" if archive_required else "disabled")
                session.add(row)
            elif row.thread_id != self.policy.thread_id:
                raise MemoryError("RUN_NOT_AUTHORIZED")
            self.logical_task_id, self.task_seq = logical_task_id, row.task_seq
        if self.config.engineering.lifecycle_enabled:
            await self.lifecycle()
        import asyncio

        from deerflow.config.memory_config import mark_memory_engineering_adopted

        await asyncio.to_thread(mark_memory_engineering_adopted, self.policy.owner)
        return row

    async def set_status(self, mode, status, *, recovery_manifest=None):
        async with self.transaction(writing=True) as (session, scope):
            row = await session.get(MemoryTaskRow, (self.scope_id, self.logical_task_id))
            if row:
                row.memory_mode, row.archive_status = mode, status
                if recovery_manifest is not None:
                    row.recovery_manifest = recovery_manifest
                elif mode == "ready" and status == "saved":
                    row.recovery_manifest = None

    async def archive(self, messages):
        payload = archive_payload(messages)
        if not payload:
            return None
        snapshot_key = digest(["archive.v1", [item["message_id"] for item in payload]])
        batch_id = digest([self.scope_id, self.policy.thread_id, snapshot_key])
        content_hash = digest(payload)
        async with self.transaction(writing=True) as (session, scope):
            row = await session.get(MemoryArchiveRow, batch_id)
            if row:
                if row.deleted:
                    raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
                if row.content_hash != content_hash:
                    raise MemoryError("VERSION_CONFLICT")
            else:
                if not self.preferences().enabled or not self.preferences().engineering.archive_enabled:
                    raise MemoryError("MEMORY_DISABLED")
                row = MemoryArchiveRow(batch_id=batch_id, scope_id=self.scope_id, thread_id=self.policy.thread_id,
                    snapshot_key=snapshot_key, content_hash=content_hash, messages=payload,
                    search_text="\n".join(canonical(item["content"]) for item in payload), recorded_at=iso(await db_now(session)), task_seq=self.task_seq)
                session.add(row)
                await self._index(session, "archive_batch", batch_id, 1, row.search_text)
                session.add(MemoryOutboxRow(event_id=digest(["extract.v1", batch_id]), scope_id=self.scope_id, batch_id=batch_id))
                scope.index_revision += 1
            task = await session.get(MemoryTaskRow, (self.scope_id, self.logical_task_id))
            if task:
                task.archive_status = "saved"
                if task.recovery_manifest:
                    positions = {identity: index for index, identity in enumerate(task.recovery_manifest["message_ids"])}
                    recovered = sorted((item for item in payload if item["message_id"] in positions), key=lambda item: positions[item["message_id"]])
                    if digest(recovered) == task.recovery_manifest["content_hash"]:
                        task.recovery_manifest, task.memory_mode = None, "ready"
        return {"batch_id": batch_id, "content_hash": content_hash, "publication_revision": 1}

    async def dispatch(self):
        async with self.transaction(writing=True) as (session, scope):
            rows = list((await session.scalars(select(MemoryOutboxRow).where(
                MemoryOutboxRow.scope_id == self.scope_id, MemoryOutboxRow.delivered.is_(False))
                .order_by(MemoryOutboxRow.event_id).limit(50))).all())
            for event in rows:
                if await session.get(MemoryInboxRow, event.event_id) is None:
                    batch = await session.get(MemoryArchiveRow, event.batch_id)
                    if batch is None or batch.deleted:
                        event.delivered = True
                        continue
                    job_id = digest(["extract.v1", self.scope_id, batch.batch_id])
                    session.add(MemoryInboxRow(event_id=event.event_id, job_id=job_id))
                    session.add(MemoryJobRow(job_id=job_id, scope_id=self.scope_id, kind="extract", epoch=scope.epoch,
                        manifest={"processor_version": "extract.v1", "batches": [{"batch_id": batch.batch_id, "content_hash": batch.content_hash}]}, available_at=iso(await db_now(session))))
                    session.add(MemoryJobBatchRow(job_id=job_id, batch_id=batch.batch_id, scope_id=self.scope_id, content_hash=batch.content_hash))
                event.delivered = True

    async def _event(self, session, scope, kind, target, revision=0, *, request_id=None, details=None):
        event_id = digest([self.scope_id, self.logical_task_id or "management", kind, target,
            "awake" if kind == "explicit_injected" else request_id or digest(details or {})])
        if await session.get(MemoryEventRow, event_id):
            return False
        session.add(MemoryEventRow(event_id=event_id, scope_id=self.scope_id, logical_task_id=self.logical_task_id or "management",
            actor=self.actor, event_type=kind, target_id=target, revision=revision, epoch=scope.epoch,
            recorded_at=iso(await db_now(session)), details=details or {}))
        return True

    async def inject(self, items, *, explicit, record=True):
        if not self.preferences().injection_enabled or not self.preferences().engineering.recall_enabled:
            raise MemoryError("MEMORY_DISABLED")
        async with self.transaction(writing=record) as (session, scope):
            for item in items:
                if item.get("target_type") != "memory":
                    batch = await session.get(MemoryArchiveRow, item.get("batch_id", ""))
                    if batch is None or batch.scope_id != self.scope_id or batch.deleted or batch.content_hash != item.get("content_hash"):
                        raise MemoryError("SOURCE_UNREADABLE")
                    await self.policy.sources(session, [{"batch_id": batch.batch_id, "content_hash": item.get("content_hash")}])
                    continue
                row = await session.get(MemoryVersionRow, (self.scope_id, item["memory_id"], item["revision"]))
                if row is None or row.deleted:
                    raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
                if row.content_hash != item.get("content_hash") or text_hash(row.content) != row.content_hash:
                    raise MemoryError("SOURCE_STALE")
                if not row.current and item.get("valid_for_current_task", True):
                    raise MemoryError("VERSION_CONFLICT")
                await self.policy.sources(session, row.source_refs)
                if not record:
                    continue
                kind = "explicit_injected" if explicit else "auto_injected"
                if await self._event(session, scope, kind, row.memory_id, row.revision):
                    if explicit and row.current:
                        row.last_awake_seq = max(row.last_awake_seq, self.task_seq)
                        row.awake_count += 1
                        if row.awake_count >= self.config.engineering.promote_after_tasks:
                            if row.tier != "active":
                                row.tier = "active"
                                scope.index_revision += 1

    async def lifecycle(self):
        config = self.preferences().engineering
        async with self.transaction(writing=True) as (session, scope):
            rows = list((await session.scalars(select(MemoryVersionRow).where(MemoryVersionRow.scope_id == self.scope_id,
                MemoryVersionRow.current.is_(True), MemoryVersionRow.deleted.is_(False)))).all())
            changed = False
            for row in rows:
                if not row.pinned and scope.task_seq - max(row.last_awake_seq, row.created_task_seq) >= config.dormant_after_tasks and row.tier != "dormant":
                    row.tier, changed = "dormant", True
            active = sorted((row for row in rows if row.tier == "active" and not row.pinned),
                key=lambda row: (row.last_awake_seq, row.created_task_seq, row.memory_id), reverse=True)
            capacity = max(0, config.active_capacity - sum(row.pinned for row in rows))
            for row in active[capacity:]:
                row.tier, changed = "dormant", True
            if changed:
                scope.index_revision += 1

    async def _rate_limit(self, session, scope, request_id):
        if not self.logical_task_id:
            raise MemoryError("RUN_NOT_AUTHORIZED")
        existing = await session.get(MemoryEventRow, digest([self.scope_id, self.logical_task_id, "call", request_id, request_id]))
        if existing:
            return
        count = await session.scalar(select(func.count()).select_from(MemoryEventRow).where(
            MemoryEventRow.scope_id == self.scope_id, MemoryEventRow.logical_task_id == self.logical_task_id,
            MemoryEventRow.event_type == "call", MemoryEventRow.actor == self.actor))
        if count >= self.config.engineering.max_calls_per_task:
            raise MemoryError("RATE_LIMITED")
        await self._event(session, scope, "call", request_id, request_id=request_id)

    @staticmethod
    def envelope(request_id, *, data=None, error=None):
        result = {"api_version": "memory.v1", "request_id": request_id, "ok": error is None,
            "usage": {"returned_tokens": 0, "billable_calls": 0, "cost": None, "currency": None}}
        if error:
            result["error"] = {"code": error.code, "message": "记忆请求暂不可用；请按错误类型重试或重新核验。", "retryable": error.retryable}
        else:
            result["data"] = data
        result["usage"]["returned_tokens"] = tokens(result)
        return result

    async def call(self, request, *, request_id, automatic=False):
        try:
            preferences = self.preferences()
            if not preferences.injection_enabled or not preferences.engineering.recall_enabled:
                raise MemoryError("MEMORY_DISABLED")
            async with self.transaction(writing=True) as (session, scope):
                if not automatic:
                    await self._rate_limit(session, scope, request_id)
                if isinstance(request, SearchRequest):
                    data = await self._search(session, scope, request)
                    for item in data["items"]:
                        await self._event(session, scope, "retrieved", item.get("memory_id") or item["batch_id"], item.get("revision", 1), request_id=request_id)
                else:
                    data = await self._get(session, scope, request)
                    await self._event(session, scope, "read", data.get("memory_id") or data["batch_id"], data.get("revision", 1), request_id=request_id)
                result = self.envelope(request_id, data=data)
                if tokens(result) > request.max_output_tokens:
                    raise MemoryError("OUTPUT_BUDGET_EXCEEDED")
                await self._event(session, scope, "audit", request_id, request_id=request_id, details={"ok": True, "returned_tokens": result["usage"]["returned_tokens"]})
            return result
        except MemoryError as exc:
            result = self.envelope(request_id, error=exc)
            # Keep failed call accounting even when result construction rolled back.
            try:
                async with self.transaction(writing=True) as (session, scope):
                    if not automatic:
                        await self._event(session, scope, "call", request_id, request_id=request_id)
                    await self._event(session, scope, "audit", request_id, request_id=request_id, details={"ok": False, "code": exc.code})
            except MemoryError:
                pass
            return result

    @staticmethod
    def _memory_data(row):
        return {"target_type": "memory", "content_kind": "derived_memory", "memory_id": row.memory_id,
            "revision": row.revision, "content_hash": row.content_hash, "type": row.type,
            "confirmation": row.confirmation, "tier": row.tier, "source_refs": copy.deepcopy(row.source_refs),
            "provenance_status": row.provenance_status, "valid_time": copy.deepcopy(row.valid_time),
            "recorded_at": row.recorded_at, "valid_for_current_task": bool(row.current)}

    async def _get(self, session, scope, request):
        if isinstance(request, GetMemoryRequest):
            row = await session.get(MemoryVersionRow, (self.scope_id, request.memory_id, request.revision))
            if row is None or row.deleted:
                raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
            if request.read_mode == "current" and not row.current:
                raise MemoryError("VERSION_CONFLICT")
            if request.expected_content_hash and request.expected_content_hash != row.content_hash:
                raise MemoryError("VERSION_CONFLICT")
            if text_hash(row.content) != row.content_hash:
                raise MemoryError("SOURCE_UNREADABLE")
            await self.policy.sources(session, row.source_refs)
            offset = request.offset_chars
            if offset > len(row.content):
                raise MemoryError("INVALID_ARGUMENT")
            end = min(len(row.content), offset + request.length_chars)
            result = self._memory_data(row)
            # Character paging may shrink to the token budget, but always advances.
            while True:
                result.update(content=row.content[offset:end], offset_chars=offset, returned_chars=end-offset,
                    total_chars=len(row.content), next_offset_chars=end if end < len(row.content) else None,
                    has_more=end < len(row.content), truncated=end < len(row.content))
                if tokens(self.envelope("x" * 64, data=result)) <= request.max_output_tokens:
                    return result
                if end <= offset + 1:
                    raise MemoryError("OUTPUT_BUDGET_EXCEEDED")
                end = offset + max(1, (end - offset) // 2)
        row = await session.get(MemoryArchiveRow, request.batch_id)
        if row is None or row.scope_id != self.scope_id or row.deleted:
            raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
        if request.expected_content_hash != row.content_hash:
            raise MemoryError("VERSION_CONFLICT")
        if digest(row.messages) != row.content_hash:
            raise MemoryError("SOURCE_UNREADABLE")
        if await session.get(MemoryDeletionRow, (self.policy.owner, "thread", row.thread_id)):
            raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
        offset = request.message_offset
        if offset > len(row.messages):
            raise MemoryError("INVALID_ARGUMENT")
        end = min(len(row.messages), offset + request.message_limit)
        while True:
            result = {"target_type": "archive_batch", "content_kind": "original_messages", "batch_id": row.batch_id,
                "content_hash": row.content_hash, "publication_revision": 1, "messages": row.messages[offset:end],
                "message_offset": offset, "next_message_offset": end if end < len(row.messages) else None,
                "has_more": end < len(row.messages), "truncated": end < len(row.messages)}
            if tokens(self.envelope("x" * 64, data=result)) <= request.max_output_tokens:
                return result
            if end <= offset + 1:
                raise MemoryError("OUTPUT_BUDGET_EXCEEDED")
            end -= 1

    @staticmethod
    def _keywords(query):
        words = re.findall(r"[a-z0-9_-]+|[\u3400-\u9fff]+", query.casefold())
        return list(dict.fromkeys([piece for word in words for piece in ([word] if not re.search(r"[\u3400-\u9fff]", word) or len(word) < 3 else [word, *[word[i:i+2] for i in range(len(word)-1)]])]))[:100]

    @staticmethod
    def _in_time(recorded, valid, request, *, archive=False):
        if request.time_range is None:
            return True
        since = request.time_range.since
        until = request.time_range.until
        def parse(value):
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        if archive or request.time_basis == "recorded_time":
            value = parse(recorded)
            return (not since or value >= parse(since)) and (not until or value <= parse(until))
        # Unknown validity never masquerades as a dated fact.
        if not valid.get("since") and not valid.get("until"):
            return False
        return (not since or not valid.get("until") or parse(valid["until"]) >= parse(since)) and (not until or not valid.get("since") or parse(valid["since"]) <= parse(until))

    def _cursor(self, scope, query_hash, offset, expires):
        body = canonical({"scope": self.scope_id, "query": query_hash, "revision": scope.index_revision,
            "epoch": scope.epoch, "offset": offset, "expires": expires})
        mac = hmac.new(bytes.fromhex(scope.cursor_secret), body.encode(), hashlib.sha256).hexdigest()
        return base64.urlsafe_b64encode(body.encode()).decode() + "." + mac

    async def _search(self, session, scope, request):
        query_hash = digest(request.model_dump(exclude={"cursor"}))
        offset = 0
        now = await db_now(session)
        if request.cursor:
            try:
                encoded, signature = request.cursor.split(".")
                body = base64.urlsafe_b64decode(encoded).decode()
                expected = hmac.new(bytes.fromhex(scope.cursor_secret), body.encode(), hashlib.sha256).hexdigest()
                data = json.loads(body)
                if (not hmac.compare_digest(signature, expected) or data["scope"] != self.scope_id
                    or data["query"] != query_hash or data["revision"] != scope.index_revision
                    or data["epoch"] != scope.epoch or data["expires"] <= now.timestamp()):
                    raise ValueError()
                offset = data["offset"]
                if not isinstance(offset, int) or offset < 0:
                    raise ValueError()
            except (ValueError, KeyError, TypeError, UnicodeError):
                raise MemoryError("CURSOR_INVALID") from None
        terms = self._keywords(request.query)
        # ponytail: scoped SQL substring matching is the portable first index;
        # an FTS/vector provider can replace it after measured recall gains.
        index_query = select(MemoryIndexRow.target_id).where(MemoryIndexRow.scope_id == self.scope_id,
            or_(*(MemoryIndexRow.search_text.contains(term, autoescape=True) for term in terms)))
        candidates = []
        if "memory" in request.targets:
            statement = select(MemoryVersionRow).where(MemoryVersionRow.scope_id == self.scope_id,
                MemoryVersionRow.current.is_(True), MemoryVersionRow.deleted.is_(False), MemoryVersionRow.tier.in_(request.tiers))
            statement = statement.where(or_(MemoryVersionRow.pinned.is_(True), MemoryVersionRow.memory_id.in_(
                index_query.where(MemoryIndexRow.target_type == "memory"))))
            if request.types:
                statement = statement.where(MemoryVersionRow.type.in_(request.types))
            for row in (await session.scalars(statement)).all():
                score = sum(term in row.content.casefold() for term in terms)
                if score == 0 and not row.pinned:
                    continue
                if not self._in_time(row.recorded_at, row.valid_time, request):
                    continue
                try:
                    await self.policy.sources(session, row.source_refs)
                except MemoryError:
                    continue
                hit = self._memory_data(row)
                hit.update(pinned=row.pinned, snippet=row.content[:200], snippet_is_partial=len(row.content)>200)
                candidates.append((score + int(row.pinned), row.memory_id, hit))
        if "archive_batch" in request.targets:
            statement = select(MemoryArchiveRow).where(MemoryArchiveRow.scope_id == self.scope_id, MemoryArchiveRow.deleted.is_(False))
            statement = statement.where(MemoryArchiveRow.batch_id.in_(index_query.where(MemoryIndexRow.target_type == "archive_batch")))
            for row in (await session.scalars(statement)).all():
                if not self._in_time(row.recorded_at, {}, request, archive=True):
                    continue
                if await session.get(MemoryDeletionRow, (self.policy.owner, "thread", row.thread_id)):
                    continue
                matched = [i for i, message in enumerate(row.messages) if any(term in canonical(message["content"]).casefold() for term in terms)]
                if not matched:
                    continue
                score = sum(term in row.search_text.casefold() for term in terms)
                position = matched[0]
                snippet = canonical(row.messages[position]["content"])
                hit = {"target_type": "archive_batch", "content_kind": "original_messages", "batch_id": row.batch_id,
                    "content_hash": row.content_hash, "publication_revision": 1,
                    "matched_message_ids": list(dict.fromkeys(row.messages[i]["message_id"] for i in matched))[:20], "message_offset": position,
                    "snippet": snippet[:200], "snippet_is_partial": len(snippet)>200 or len(row.messages)>1,
                    "recorded_at": row.recorded_at, "time_basis": "recorded_time"}
                candidates.append((score, row.batch_id, hit))
        candidates.sort(key=lambda item: (-item[0], item[1]))
        selected = []
        for index, (score, identity, hit) in enumerate(candidates[offset:offset+request.limit], start=offset+1):
            hit["match_info"] = {"method": "keyword", "rank": index, "score": score}
            proposed = [*selected, hit]
            # Leave room for the envelope and an opaque next-page cursor.
            if tokens(proposed) + 260 > request.max_output_tokens:
                if not selected:
                    raise MemoryError("OUTPUT_BUDGET_EXCEEDED")
                break
            selected = proposed
        next_offset = offset + len(selected)
        more = next_offset < len(candidates)
        cursor = self._cursor(scope, query_hash, next_offset, int((now + timedelta(minutes=15)).timestamp())) if more else None
        return {"items": selected, "next_cursor": cursor, "has_more": more, "truncated": more,
            "index_revision": str(scope.index_revision)}

    async def migrate_legacy(self):
        """Import once, retain the source JSON and a verified immutable backup."""
        if not self.policy.project_id:
            return
        import asyncio

        from deerflow.agents.memory.project import get_project_memory_storage

        path = get_project_memory_storage().file_path(self.policy.project_id, user_id=self.policy.owner)
        marker = digest([self.scope_id, "legacy-migration.v1"])
        async with self.transaction() as (session, scope):
            if await session.get(MemoryEventRow, marker):
                return

        def read_backup():
            if path.with_name("memory.deleted").exists() or not path.exists():
                return None
            data = path.read_bytes()
            original = json.loads(data)
            backup = path.with_name("memory.pre-engineering." + hashlib.sha256(data).hexdigest() + ".json")
            try:
                with backup.open("xb") as handle:
                    handle.write(data)
            except FileExistsError:
                pass
            if backup.read_bytes() != data:
                raise OSError("Legacy memory backup verification failed")
            return original, hashlib.sha256(data).hexdigest()

        material = await asyncio.to_thread(read_backup)
        if material is None:
            return
        original, original_hash = material
        if original.get("scope", {}).get("projectId") != self.policy.project_id:
            raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
        async with self.transaction(writing=True) as (session, scope):
            if path.with_name("memory.deleted").exists() or await session.get(MemoryEventRow, marker):
                return
            count = 0
            now = iso(await db_now(session))
            for collection, kind, confirmation in (("confirmedFacts", "background", "confirmed"), ("workingAssumptions", "assumption", "unverified")):
                for index, fact in enumerate(original.get(collection, [])):
                    if not isinstance(fact, dict) or not isinstance(fact.get("content"), str) or not fact["content"].strip():
                        continue
                    memory_id = digest([self.scope_id, "legacy", collection, fact.get("id") or index])
                    if await session.get(MemoryVersionRow, (self.scope_id, memory_id, 1)):
                        continue
                    session.add(MemoryVersionRow(scope_id=self.scope_id, memory_id=memory_id, revision=1, current=True,
                        content=fact["content"], content_hash=text_hash(fact["content"]), type=kind, confirmation=confirmation,
                        source_refs=[{"ref_id": str(fact.get("id") or f"legacy-{index}")[:256], "source_version": original_hash,
                            "status": "readable"}], provenance_status="legacy_source", valid_time={"since": None, "until": None},
                        recorded_at=now, created_task_seq=scope.task_seq, change_id=digest([marker, memory_id])))
                    await self._index(session, "memory", memory_id, 1, fact["content"])
                    count += 1
            workflow = original.get("workflowState")
            if isinstance(workflow, dict) and workflow:
                content = canonical(workflow)
                memory_id = digest([self.scope_id, "legacy-workflow"])
                session.add(MemoryVersionRow(scope_id=self.scope_id, memory_id=memory_id, revision=1, current=True,
                    content=content, content_hash=text_hash(content), type="workflow", confirmation="not_applicable",
                    source_refs=[{"ref_id": "legacy-workflow", "source_version": original_hash, "status": "readable"}],
                    provenance_status="legacy_source", valid_time={"since": None, "until": None}, recorded_at=now,
                    created_task_seq=scope.task_seq, change_id=digest([marker, memory_id])))
                await self._index(session, "memory", memory_id, 1, content)
                count += 1
            session.add(MemoryEventRow(event_id=marker, scope_id=self.scope_id, logical_task_id=self.logical_task_id or "migration",
                actor="migration", event_type="migration", target_id=original_hash, revision=1, epoch=scope.epoch,
                recorded_at=now, details={"count": count, "source_hash": original_hash}))
            scope.index_revision += 1

    async def dream(self):
        if not self.preferences().engineering.distillation_enabled or not self.preferences().enabled:
            raise MemoryError("MEMORY_DISABLED")
        async with self.transaction(writing=True) as (session, scope):
            covered = select(MemoryJobBatchRow.batch_id).join(MemoryJobRow, MemoryJobRow.job_id == MemoryJobBatchRow.job_id).where(
                MemoryJobBatchRow.scope_id == self.scope_id, MemoryJobRow.kind == "dream")
            # Fixed oldest-unhandled windows drain history instead of repeatedly
            # consolidating the same ten latest batches. Review/rejection is a
            # disposition: only explicit retry can revisit that frozen manifest.
            batches = list((await session.scalars(select(MemoryArchiveRow).where(MemoryArchiveRow.scope_id == self.scope_id,
                MemoryArchiveRow.deleted.is_(False), MemoryArchiveRow.batch_id.not_in(covered))
                .order_by(MemoryArchiveRow.recorded_at, MemoryArchiveRow.batch_id).limit(10))).all())
            if not batches:
                existing = await session.scalar(select(MemoryJobRow.job_id).where(MemoryJobRow.scope_id == self.scope_id,
                    MemoryJobRow.kind == "dream").order_by(MemoryJobRow.available_at.desc(), MemoryJobRow.job_id).limit(1))
                if existing:
                    return existing
                raise MemoryError("SOURCE_UNREADABLE")
            # Never silently omit an oversized source. A smaller fixed window
            # can still be processed; a single oversized batch needs review.
            limit = self.config.engineering.max_input_tokens - self.config.engineering.reserve_output_tokens - self.config.engineering.safety_margin_tokens
            selected, size = [], 4096
            for batch in batches:
                batch_size = len(canonical(batch.messages).encode("utf-8"))
                if selected and size + batch_size > limit:
                    break
                selected.append(batch)
                size += batch_size
            manifest = {"processor_version": "dream.v2", "batches": [{"batch_id": row.batch_id, "content_hash": row.content_hash} for row in selected]}
            job_id = digest([self.scope_id, manifest])
            if await session.get(MemoryJobRow, job_id) is None:
                session.add(MemoryJobRow(job_id=job_id, scope_id=self.scope_id, kind="dream", manifest=manifest,
                    epoch=scope.epoch, available_at=iso(await db_now(session))))
                session.add_all(MemoryJobBatchRow(job_id=job_id, batch_id=ref["batch_id"], scope_id=self.scope_id,
                    content_hash=ref["content_hash"]) for ref in manifest["batches"])
        return job_id

    async def claim(self):
        config = self.preferences().engineering
        if not self.preferences().enabled:
            return None
        async with self.transaction(writing=True) as (session, scope):
            now = await db_now(session)
            running = await session.scalar(select(MemoryJobRow.job_id).where(MemoryJobRow.scope_id == self.scope_id,
                MemoryJobRow.state == "running", MemoryJobRow.lease_until > iso(now)).limit(1))
            if running:
                return None
            day = now.replace(hour=0, minute=0, second=0, microsecond=0)
            used = await session.scalar(select(func.count()).select_from(MemoryAttemptRow).where(
                MemoryAttemptRow.scope_id == self.scope_id, MemoryAttemptRow.reserved.is_(True),
                MemoryAttemptRow.started_at >= iso(day), MemoryAttemptRow.started_at < iso(day + timedelta(days=1))))
            if used >= config.background_calls_per_day:
                await session.execute(update(MemoryJobRow).where(MemoryJobRow.scope_id == self.scope_id,
                    MemoryJobRow.state.in_(["pending", "retry_wait"])).values(state="waiting_budget", reason="daily_budget_exhausted"))
                return None
            kinds = (["extract"] if config.extraction_enabled else []) + (["dream"] if config.distillation_enabled else [])
            rows = list((await session.scalars(select(MemoryJobRow).where(MemoryJobRow.scope_id == self.scope_id,
                MemoryJobRow.kind.in_(kinds), MemoryJobRow.available_at <= iso(now),
                or_(MemoryJobRow.state.in_(["pending", "retry_wait", "waiting_budget"]),
                    (MemoryJobRow.state == "running") & (MemoryJobRow.lease_until <= iso(now))))
                .order_by(MemoryJobRow.available_at, MemoryJobRow.job_id).limit(20))).all())
            for row in rows:
                enabled = config.extraction_enabled if row.kind == "extract" else config.distillation_enabled
                eligible = row.state in {"pending", "retry_wait", "waiting_budget"} or (row.state == "running" and row.lease_until <= iso(now))
                if not eligible or not enabled or row.available_at > iso(now):
                    continue
                try:
                    await self.policy.sources(session, row.manifest["batches"])
                except MemoryError as exc:
                    row.state, row.reason, row.receipt = "cancelled", exc.code, {"disposition": "cancelled", "successful": False}
                    row.candidate = None
                    continue
                if row.attempts >= config.max_attempts:
                    row.state, row.reason = "dead_letter", "attempts_exhausted"
                    continue
                row.state, row.reason = "running", None
                row.generation += 1
                row.attempts += 1
                row.epoch = scope.epoch
                row.lease_until = iso(now + timedelta(seconds=config.lease_seconds))
                row.usage = [*row.usage, {"generation": row.generation, "started_at": iso(now), "billable_calls": 0,
                    "tokens": None, "cost": None, "status": "reserved"}]
                material = []
                for ref in row.manifest["batches"]:
                    batch = await session.get(MemoryArchiveRow, ref["batch_id"])
                    material.append({"batch_id": batch.batch_id, "messages": [item for item in batch.messages if item["role"] == "user"]})
                terms = self._keywords(" ".join(str(item["content"]) for batch in material for item in batch["messages"])[:16384])[:32]
                relevant = select(MemoryIndexRow.target_id).where(MemoryIndexRow.scope_id == self.scope_id,
                    MemoryIndexRow.target_type == "memory", or_(*(MemoryIndexRow.search_text.contains(term, autoescape=True) for term in terms))) if terms else select(MemoryIndexRow.target_id).where(False)
                memories = list((await session.scalars(select(MemoryVersionRow).where(MemoryVersionRow.scope_id == self.scope_id,
                    MemoryVersionRow.current.is_(True), MemoryVersionRow.deleted.is_(False),
                    or_(MemoryVersionRow.memory_id.in_(relevant), MemoryVersionRow.pinned.is_(True)))
                    .order_by(MemoryVersionRow.pinned.desc(), MemoryVersionRow.last_awake_seq.desc(), MemoryVersionRow.memory_id).limit(30))).all())
                # Bound background input separately, with no partial source messages.
                input_data = {"originals": material, "memories": []}
                budget = config.max_input_tokens - config.reserve_output_tokens - config.safety_margin_tokens - 4096
                for item in memories:
                    try:
                        await self.policy.sources(session, item.source_refs)
                    except MemoryError:
                        continue
                    entry = {"memory_id": item.memory_id, "revision": item.revision, "content": item.content,
                        "confirmation": item.confirmation, "type": item.type, "valid_time": item.valid_time}
                    if len(canonical({**input_data, "memories": [*input_data["memories"], entry]}).encode("utf-8")) <= budget:
                        input_data["memories"].append(entry)
                if len(canonical(input_data).encode("utf-8")) > budget:
                    row.state, row.reason = "needs_review", "background_input_too_large"
                    row.attempts -= 1
                    row.usage = row.usage[:-1]
                    continue
                session.add(MemoryAttemptRow(job_id=row.job_id, generation=row.generation, scope_id=self.scope_id,
                    started_at=iso(now), reserved=True))
                return {"job_id": row.job_id, "generation": row.generation, "epoch": row.epoch, "input": input_data, "kind": row.kind}
        return None

    async def renew(self, claim):
        async with self.transaction(writing=True) as (session, scope):
            row = await session.get(MemoryJobRow, claim["job_id"])
            now = await db_now(session)
            if not row or row.state != "running" or row.generation != claim["generation"] or row.epoch != scope.epoch or row.lease_until <= iso(now):
                return False
            row.lease_until = iso(now + timedelta(seconds=self.config.engineering.lease_seconds))
        return True

    async def mark_model_started(self, claim):
        """Reserve is distinct from an attempted provider call; fence before send."""
        async with self.transaction(writing=True) as (session, scope):
            row = await session.get(MemoryJobRow, claim["job_id"])
            if not row or row.state != "running" or row.generation != claim["generation"] or row.epoch != scope.epoch or row.lease_until <= iso(await db_now(session)):
                return False
            preferences = self.preferences()
            enabled = preferences.engineering.extraction_enabled if row.kind == "extract" else preferences.engineering.distillation_enabled
            if not preferences.enabled or not enabled:
                return False
            await self.policy.sources(session, row.manifest["batches"])
            row.usage = [dict(attempt, billable_calls=1, status="started") if attempt["generation"] == claim["generation"] else attempt for attempt in row.usage]
        return True

    async def finish(self, claim, candidates=None, *, error=None, usage=None):
        # A late result may only settle its own usage, even after source deletion.
        async with self.sf() as session:
            await session.execute(update(MemoryScopeRow).where(MemoryScopeRow.scope_id == self.scope_id).values(epoch=MemoryScopeRow.epoch))
            row = await session.get(MemoryJobRow, claim["job_id"])
            if row is None or row.scope_id != self.scope_id:
                return False
            row.usage = [dict(attempt, status=("failed" if error else "returned") if attempt.get("billable_calls") or usage else "not_started",
                billable_calls=1 if usage else attempt.get("billable_calls", 0), tokens=usage)
                if attempt["generation"] == claim["generation"] else attempt for attempt in row.usage]
            attempt = await session.get(MemoryAttemptRow, (row.job_id, claim["generation"]))
            if attempt:
                attempt.reserved = any(item.get("status") != "not_started" for item in row.usage if item["generation"] == claim["generation"])
            await session.commit()
        try:
            return await self._finish(claim, candidates, error=error, usage=usage)
        except MemoryError:
            return False

    async def _finish(self, claim, candidates=None, *, error=None, usage=None):
        from app.ndt.memory.contracts import CandidateSet

        async with self.transaction(writing=True) as (session, scope):
            row = await session.get(MemoryJobRow, claim["job_id"])
            now = await db_now(session)
            if row is None:
                raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
            if row.state != "running" or row.generation != claim["generation"] or row.epoch != scope.epoch or claim["epoch"] != scope.epoch or row.lease_until <= iso(now):
                await self._event(session, scope, "late_result", row.job_id, request_id=str(claim["generation"]), details={"generation": claim["generation"]})
                return False
            preferences = self.preferences()
            processor_enabled = preferences.engineering.extraction_enabled if row.kind == "extract" else preferences.engineering.distillation_enabled
            if not preferences.enabled or (self.actor == "background" and not processor_enabled):
                row.state, row.reason, row.candidate = "cancelled", "MEMORY_DISABLED", None
                row.receipt = {"disposition": "disabled", "successful": False}
                return False
            try:
                await self.policy.sources(session, row.manifest["batches"])
            except MemoryError as exc:
                row.state, row.reason, row.candidate = "cancelled", exc.code, None
                row.receipt = {"disposition": "source_unavailable", "successful": False}
                return False
            if error:
                row.reason = error
                if error in {"safety_termination", "source_forged", "invalid_confirmation", "background_input_too_large"}:
                    row.state = "needs_review"
                elif row.attempts >= self.config.engineering.max_attempts:
                    row.state = "dead_letter"
                else:
                    row.state = "retry_wait"
                    row.available_at = iso(now + timedelta(seconds=min(300, 2 ** row.attempts * 5) + secrets.randbelow(5)))
                return False
            try:
                parsed = CandidateSet.model_validate(candidates)
            except ValueError:
                row.state, row.reason = "needs_review", "invalid_candidate"
                return False
            row.candidate = parsed.model_dump()
            batch_ids = {ref["batch_id"] for ref in row.manifest["batches"]}
            validated = []
            seen = set()
            for candidate in parsed.candidates:
                batch = await session.get(MemoryArchiveRow, candidate.batch_id)
                message = next((item for item in batch.messages if item["message_id"] == candidate.message_id), None) if batch and candidate.batch_id in batch_ids else None
                raw_text = message["content"] if message and isinstance(message["content"], str) else canonical(message["content"]) if message else ""
                if not message or message["role"] != "user" or candidate.quote not in raw_text:
                    row.state, row.reason = "needs_review", "source_forged"
                    return False
                if candidate.valid_time and any(value and value not in candidate.quote for value in
                    (candidate.valid_time.since, candidate.valid_time.until)):
                    row.state, row.reason = "needs_review", "source_forged"
                    return False
                memory_id = candidate.memory_id or digest([self.scope_id, candidate.type, candidate.content.casefold()])
                if memory_id in seen:
                    row.state, row.reason = "needs_review", "duplicate_candidate"
                    return False
                seen.add(memory_id)
                current = await session.scalar(select(MemoryVersionRow).where(MemoryVersionRow.scope_id == self.scope_id,
                    MemoryVersionRow.memory_id == memory_id, MemoryVersionRow.current.is_(True)))
                if current and current.deleted:
                    row.state, row.reason = "needs_review", "deleted_memory"
                    return False
                if current and current.confirmation == "confirmed":
                    row.state, row.reason = "needs_review", "invalid_confirmation"
                    return False
                valid_time = candidate.valid_time.model_dump() if candidate.valid_time else {"since": None, "until": None}
                if current and current.content == candidate.content and current.type == candidate.type and current.valid_time == valid_time:
                    continue
                if (current.revision if current else 0) != candidate.expected_revision:
                    row.state, row.reason = "needs_review", "VERSION_CONFLICT"
                    return False
                if current and current.type != candidate.type:
                    row.state, row.reason = "needs_review", "type_conflict"
                    return False
                ref = {"ref_id": candidate.message_id, "source_version": "archive.v1", "batch_id": batch.batch_id,
                    "content_hash": batch.content_hash, "status": "readable"}
                refs = list({canonical(item): item for item in [*(current.source_refs if current else []), ref]}.values())
                validated.append((candidate, memory_id, current, refs))
            changes = []
            for candidate, memory_id, current, refs in validated:
                revision = current.revision + 1 if current else 1
                change_id = digest([row.job_id, memory_id, candidate.content])
                if current:
                    current.current = False
                session.add(MemoryVersionRow(scope_id=self.scope_id, memory_id=memory_id, revision=revision, current=True,
                    content=candidate.content, content_hash=text_hash(candidate.content), type=candidate.type,
                    confirmation="not_applicable" if candidate.type == "workflow" else "unverified",
                    tier=current.tier if current else "active", pinned=current.pinned if current else False,
                    source_refs=refs, provenance_status="linked", valid_time=candidate.valid_time.model_dump() if candidate.valid_time else {"since": None, "until": None},
                    recorded_at=iso(now), created_task_seq=current.created_task_seq if current else scope.task_seq,
                    last_awake_seq=current.last_awake_seq if current else 0, awake_count=current.awake_count if current else 0,
                    change_id=change_id))
                await self._index(session, "memory", memory_id, revision, candidate.content)
                changes.append(change_id)
            row.state, row.reason = "succeeded", None
            row.receipt = {"successful": True, "no_change": not changes, "change_ids": changes,
                "batches": row.manifest["batches"], "recorded_at": iso(now)}
            scope.index_revision += int(bool(changes))
        if self.config.engineering.lifecycle_enabled:
            await self.lifecycle()
        return True

    async def retry_job(self, job_id, *, reject=False):
        async with self.transaction(writing=True) as (session, scope):
            row = await session.get(MemoryJobRow, job_id)
            if row is None or row.scope_id != self.scope_id:
                raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
            await self.policy.sources(session, row.manifest["batches"])
            if row.state not in {"needs_review", "dead_letter", "retry_wait", "waiting_budget"}:
                raise MemoryError("VERSION_CONFLICT")
            row.generation += 1
            row.reason = "human_rejected" if reject else None
            row.candidate = None if reject else row.candidate
            if reject:
                row.state = "cancelled"
                row.receipt = {"successful": False, "disposition": "human_rejected"}
            else:
                row.state, row.attempts = "pending", 0
                row.available_at = iso(await db_now(session))
                row.epoch = scope.epoch
            await self._event(session, scope, "job_reject" if reject else "job_retry", job_id,
                request_id=str(row.generation))

    async def rollback(self, change_id, expected_revision):
        if not self.preferences().enabled:
            raise MemoryError("MEMORY_DISABLED")
        async with self.transaction(writing=True) as (session, scope):
            target = await session.scalar(select(MemoryVersionRow).where(MemoryVersionRow.scope_id == self.scope_id,
                MemoryVersionRow.change_id == change_id, MemoryVersionRow.deleted.is_(False)))
            if target is None:
                raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
            current = await session.scalar(select(MemoryVersionRow).where(MemoryVersionRow.scope_id == self.scope_id,
                MemoryVersionRow.memory_id == target.memory_id, MemoryVersionRow.current.is_(True), MemoryVersionRow.deleted.is_(False)))
            prior = await session.get(MemoryVersionRow, (self.scope_id, target.memory_id, target.revision-1))
            if current is None or current.revision != expected_revision or (prior is not None and prior.deleted):
                raise MemoryError("VERSION_CONFLICT")
            await self.policy.sources(session, (prior or target).source_refs)
            scope.epoch += 1  # revoke every in-flight candidate before compensation
            current.current = False
            compensation_id = digest([self.scope_id, "rollback", change_id, expected_revision])
            values = {column.name: copy.deepcopy(getattr(prior or target, column.name)) for column in MemoryVersionRow.__table__.columns}
            values.update(revision=current.revision+1, current=True, change_id=compensation_id, recorded_at=iso(await db_now(session)))
            if prior is None:
                values.update(content="", content_hash=text_hash(""), deleted=True)
            session.add(MemoryVersionRow(**values))
            await self._index(session, "memory", target.memory_id, values["revision"], values["content"])
            await self._event(session, scope, "rollback", compensation_id, details={"change_id": change_id, "from_revision": current.revision})
            scope.index_revision += 1
        return compensation_id

    async def _index(self, session, target_type, target_id, revision, content):
        row = await session.get(MemoryIndexRow, (self.scope_id, target_type, target_id))
        if row is None:
            session.add(MemoryIndexRow(scope_id=self.scope_id, target_type=target_type, target_id=target_id,
                revision=revision, search_text=content.casefold()))
        else:
            row.revision, row.search_text = revision, content.casefold()

    async def rebuild_index(self):
        async with self.transaction(writing=True) as (session, scope):
            await session.execute(delete(MemoryIndexRow).where(MemoryIndexRow.scope_id == self.scope_id))
            batches = list((await session.scalars(select(MemoryArchiveRow).where(MemoryArchiveRow.scope_id == self.scope_id,
                MemoryArchiveRow.deleted.is_(False)))).all())
            versions = list((await session.scalars(select(MemoryVersionRow).where(MemoryVersionRow.scope_id == self.scope_id,
                MemoryVersionRow.current.is_(True), MemoryVersionRow.deleted.is_(False)))).all())
            for row in batches:
                if digest(row.messages) != row.content_hash:
                    continue
                if await session.get(MemoryDeletionRow, (self.policy.owner, "thread", row.thread_id)):
                    continue
                await self._index(session, "archive_batch", row.batch_id, 1, "\n".join(canonical(item["content"]) for item in row.messages))
            for row in versions:
                try:
                    await self.policy.sources(session, row.source_refs)
                except MemoryError:
                    continue
                await self._index(session, "memory", row.memory_id, row.revision, row.content)
            scope.index_revision += 1
        return scope.index_revision

    async def status(self):
        async with self.transaction() as (session, scope):
            versions = list((await session.scalars(select(MemoryVersionRow).where(MemoryVersionRow.scope_id == self.scope_id,
                MemoryVersionRow.current.is_(True), MemoryVersionRow.deleted.is_(False)))).all())
            jobs = list((await session.scalars(select(MemoryJobRow).where(MemoryJobRow.scope_id == self.scope_id)
                .order_by(MemoryJobRow.available_at, MemoryJobRow.job_id))).all())
            batches = list((await session.scalars(select(MemoryArchiveRow).where(MemoryArchiveRow.scope_id == self.scope_id,
                MemoryArchiveRow.deleted.is_(False)).order_by(MemoryArchiveRow.recorded_at, MemoryArchiveRow.batch_id))).all())
            disposed = set()
            succeeded = set()
            for job in jobs:
                if job.receipt:
                    disposed.update(ref["batch_id"] for ref in job.manifest["batches"])
                    if job.receipt.get("successful"):
                        succeeded.update(ref["batch_id"] for ref in job.manifest["batches"])
            watermark = 0
            for batch in batches:
                if batch.batch_id not in disposed:
                    break
                watermark += 1
            tasks = list((await session.scalars(select(MemoryTaskRow).where(MemoryTaskRow.scope_id == self.scope_id)
                .order_by(MemoryTaskRow.task_seq.desc()).limit(20))).all())
            history = list((await session.scalars(select(MemoryVersionRow).where(MemoryVersionRow.scope_id == self.scope_id,
                MemoryVersionRow.deleted.is_(False)).order_by(MemoryVersionRow.recorded_at.desc()).limit(50))).all())
            changes = []
            current_revisions = {row.memory_id: row.revision for row in versions}
            for version in history:
                try:
                    await self.policy.sources(session, version.source_refs)
                except MemoryError:
                    continue
                changes.append({"change_id": version.change_id, "memory_id": version.memory_id, "revision": version.revision,
                    "current_revision": current_revisions.get(version.memory_id), "content": version.content,
                    "confirmation": version.confirmation, "source_refs": version.source_refs})
            return {"scope_kind": scope.kind, "resource_id": scope.resource_id, "task_seq": scope.task_seq,
                "active": sum(row.tier == "active" for row in versions), "dormant": sum(row.tier == "dormant" for row in versions),
                "archived_batches": len(batches), "successful_batches": len(succeeded), "disposition_watermark": watermark,
                "changes": changes,
                "tasks": [{"logical_task_id": row.logical_task_id, "thread_id": row.thread_id, "memory_mode": row.memory_mode,
                    "archive_status": row.archive_status, "recovery_available": row.recovery_manifest is not None} for row in tasks],
                "jobs": [{"job_id": row.job_id, "kind": row.kind, "state": row.state, "reason": row.reason,
                    "attempts": row.attempts, "generation": row.generation, "manifest": row.manifest, "candidate": row.candidate,
                    "receipt": row.receipt, "usage": row.usage} for row in jobs]}


async def delete_memory_resources(factory, *, owner, kind, resource_id):
    """Logical isolation and owned-payload cleanup in one transaction, before outer deletion."""
    async with factory() as session:
        import asyncio

        from deerflow.agents.memory.project import get_project_memory_storage

        key = (owner, kind, resource_id)
        if await session.get(MemoryDeletionRow, key):
            return
        legacy_projects = {resource_id} if kind == "project" else set()
        if kind == "thread":
            thread = await session.get(ThreadMetaRow, resource_id)
            if thread and thread.user_id == owner:
                binding = await session.get(NdtAgentThreadRow, (owner, resource_id))
                project = binding.project_id if binding else (thread.metadata_json or {}).get("project_id")
                if project:
                    legacy_projects.add(project)
        for project in legacy_projects:
            await asyncio.to_thread(get_project_memory_storage().quarantine, project, user_id=owner)
        affected_scopes = select(MemoryArchiveRow.scope_id).where(MemoryArchiveRow.thread_id == resource_id)
        scopes = list((await session.scalars(select(MemoryScopeRow).where(MemoryScopeRow.owner == owner,
            or_((MemoryScopeRow.kind == kind) & (MemoryScopeRow.resource_id == resource_id),
                (MemoryScopeRow.kind == "project") & MemoryScopeRow.resource_id.in_(legacy_projects),
                MemoryScopeRow.scope_id.in_(affected_scopes) if kind == "thread" else False))
            .order_by(MemoryScopeRow.scope_id))).all())
        for scope in scopes:
            await session.execute(update(MemoryScopeRow).where(MemoryScopeRow.scope_id == scope.scope_id).values(epoch=MemoryScopeRow.epoch+1))
            await session.refresh(scope)
        affected = 0
        for scope in scopes:
            whole = scope.kind == kind and scope.resource_id == resource_id
            batches = list((await session.scalars(select(MemoryArchiveRow).where(MemoryArchiveRow.scope_id == scope.scope_id,
                *([] if whole else [MemoryArchiveRow.thread_id == resource_id] if kind == "thread" else [MemoryArchiveRow.batch_id == ""])))) .all())
            batch_ids = {row.batch_id for row in batches}
            if scope.kind == "project" and (whole or batch_ids):
                await asyncio.to_thread(get_project_memory_storage().quarantine, scope.resource_id, user_id=owner)
            versions = list((await session.scalars(select(MemoryVersionRow).where(MemoryVersionRow.scope_id == scope.scope_id))).all())
            for row in batches:
                row.deleted, row.messages, row.search_text = True, [], ""
            for row in versions:
                if whole or any(ref.get("batch_id") in batch_ids for ref in row.source_refs) or (kind == "thread" and scope.resource_id in legacy_projects and row.provenance_status == "legacy_source"):
                    row.deleted, row.content, row.source_refs = True, "", []
                    affected += 1
                    await session.execute(delete(MemoryIndexRow).where(MemoryIndexRow.scope_id == scope.scope_id,
                        MemoryIndexRow.target_type == "memory", MemoryIndexRow.target_id == row.memory_id))
            for batch_id in batch_ids:
                await session.execute(delete(MemoryIndexRow).where(MemoryIndexRow.scope_id == scope.scope_id,
                    MemoryIndexRow.target_type == "archive_batch", MemoryIndexRow.target_id == batch_id))
            jobs = list((await session.scalars(select(MemoryJobRow).where(MemoryJobRow.scope_id == scope.scope_id))).all())
            for job in jobs:
                if whole or any(ref["batch_id"] in batch_ids for ref in job.manifest["batches"]):
                    job.state, job.candidate, job.reason = "cancelled", None, "source_deleted"
                    job.generation += 1
                    job.receipt = {"successful": False, "disposition": "deleted"}
            if whole:
                scope.deleted = True
            scope.index_revision += 1
        session.add(MemoryDeletionRow(owner=owner, kind=kind, resource_id=resource_id,
            deletion_id=digest([owner, kind, resource_id]), recorded_at=iso(await db_now(session)),
            receipt={"logical_isolation": "completed", "database_payload_cleanup": "completed", "versions": affected,
                "legacy_backup_cleanup": "completed", "external_backup_cleanup": "requires_retention_policy"}))
        await session.commit()
