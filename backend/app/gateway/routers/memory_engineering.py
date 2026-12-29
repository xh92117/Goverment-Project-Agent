"""Authenticated personal controls, recovery and review for NDT memory.v1."""

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field
from sqlalchemy import select, update

from app.ndt.memory.contracts import CandidateSet, GetRequest, SearchRequest, StrictModel
from app.ndt.memory.models import MemoryArchiveRow, MemoryScopeRow, MemoryTaskRow
from app.ndt.memory.service import MemoryError, MemoryService, archive_payload, digest
from deerflow.config.app_config import get_app_config
from deerflow.config.memory_config import MemoryEngineeringConfig, set_user_memory_preferences, user_memory_config
from deerflow.config.summarization_config import user_summarization_config
from deerflow.persistence.engine import get_session_factory
from deerflow.persistence.thread_meta.model import ThreadMetaRow
from deerflow.runtime.user_context import require_current_user

router = APIRouter(prefix="/api/memory/engineering", tags=["memory"])


class Preferences(StrictModel):
    enabled: bool | None = None
    injection_enabled: bool | None = None
    archive_enabled: bool | None = None
    recall_enabled: bool | None = None
    lifecycle_enabled: bool | None = None
    extraction_enabled: bool | None = None
    distillation_enabled: bool | None = None
    shadow_recall: bool | None = None


class JobDecision(StrictModel):
    reject: bool = False
    candidates: CandidateSet | None = None
    expected_generation: int | None = Field(default=None, ge=0)


class Rollback(StrictModel):
    change_id: str = Field(min_length=1, max_length=64)
    expected_revision: int = Field(ge=1)


class ContextPreview(StrictModel):
    ndt_web_search_enabled: bool = False
    thread_id: str = Field(default="", max_length=255)
    project_id: str = Field(default="", max_length=255)
    mode: Literal["general", "qa", "plan", "analysis", "report"] = "general"
    model_name: str = Field(default="", max_length=255)
    draft: str = Field(default="", max_length=1_000_000)


class CompressionPreference(StrictModel):
    enabled: bool


@router.get("/compression")
async def get_compression():
    owner = str(require_current_user().id)
    return {"enabled": user_summarization_config(get_app_config().summarization, owner).enabled}


@router.patch("/compression")
async def patch_compression(body: CompressionPreference):
    owner = str(require_current_user().id)
    set_user_memory_preferences(owner, {"summarization_enabled": body.enabled})
    return {"enabled": user_summarization_config(get_app_config().summarization, owner).enabled}


@router.post("/context")
async def preview_context(body: ContextPreview, request: Request):
    """Read the working checkpoint, not paginated UI history or cumulative usage.

    Build the same system/tool definitions as a run, but never execute hooks,
    register a task, reserve budget, or call a provider.
    """
    from langchain_core.messages import HumanMessage, SystemMessage, convert_to_messages

    from app.ndt.agent import make_ndt_agent
    from app.ndt.kb.handoff import project_lead_context_messages
    from app.ndt.memory.service import MemoryAccessPolicy
    from deerflow.agents.context_budget import context_budget
    from deerflow.config.memory_config import user_memory_config

    owner = str(require_current_user().id)
    thread_id = body.thread_id or "context-preview"
    policy = MemoryAccessPolicy(owner, body.project_id, thread_id)
    async with factory()() as session:
        try:
            await policy.check(session, thread=bool(body.thread_id))
        except MemoryError as exc:
            raise HTTPException(404, "对话范围不存在或不可访问。") from exc
        if body.thread_id:
            row = await session.get(ThreadMetaRow, body.thread_id)
            if row.assistant_id != "ndt":
                raise HTTPException(404, "对话范围不存在或不可访问。")
    config = get_app_config()
    if body.model_name and config.get_model_config(body.model_name) is None:
        raise HTTPException(422, "所选模型已不可用，请重新选择。")
    if not config.models:
        raise HTTPException(503, {"code": "NO_CHAT_MODEL", "message": "未配置对话模型。"})
    checkpointer = getattr(request.app.state, "checkpointer", None)
    checkpoint = await checkpointer.aget_tuple({"configurable": {"thread_id": thread_id}}) if body.thread_id and checkpointer else None
    if body.thread_id and checkpointer is None:
        raise HTTPException(503, "上下文暂不可读取。")
    messages = convert_to_messages(checkpoint.checkpoint.get("channel_values", {}).get("messages", [])) if checkpoint else []
    model, prompt, tools = make_ndt_agent({"configurable": {"thread_id": thread_id, "project_id": body.project_id,
        "ndt_mode": body.mode, "ndt_web_search_enabled": body.ndt_web_search_enabled,
        **({"model_name": body.model_name} if body.model_name else {})}}, app_config=config, context_only=True)
    if body.draft:
        messages.append(HumanMessage(body.draft))
    budget = context_budget(model, user_memory_config(config.memory, owner).engineering,
                            project_lead_context_messages(messages), SystemMessage(prompt), tools)
    return {**budget, "phase": "preview", "includes_draft": bool(body.draft),
        "summarization_enabled": user_summarization_config(config.summarization, owner).enabled}


def config_response(owner):
    config = user_memory_config(get_app_config().memory, owner)
    return {"enabled": config.enabled, "injection_enabled": config.injection_enabled,
        "engineering": config.engineering.model_dump()}


def factory():
    value = get_session_factory()
    if value is None:
        raise HTTPException(503, "记忆存储暂不可用。")
    return value


async def service_for(thread_id):
    owner = str(require_current_user().id)
    sf = factory()
    async with sf() as session:
        thread = await session.get(ThreadMetaRow, thread_id)
        if thread is None or thread.user_id != owner:
            raise HTTPException(404, "记忆范围不存在或不可访问。")
        project_id = (thread.metadata_json or {}).get("project_id", "")
        from app.ndt.models import NdtAgentThreadRow
        binding = await session.get(NdtAgentThreadRow, (owner, thread_id))
        if binding:
            project_id = binding.project_id
    service = MemoryService(sf, owner=owner, project_id=project_id, thread_id=thread_id,
        config=get_app_config().memory, actor="management")
    from datetime import UTC, datetime
    service.logical_task_id = digest(["management", owner, datetime.now(UTC).date().isoformat()])
    try:
        await service.initialize()
    except MemoryError as exc:
        raise HTTPException(404, "记忆范围不存在或不可访问。") from exc
    return service


def http_error(exc):
    code = 404 if exc.code == "NOT_FOUND_OR_FORBIDDEN" else 409 if exc.code in {"VERSION_CONFLICT", "SOURCE_STALE"} else 422
    return HTTPException(code, {"code": exc.code, "message": "操作未提交，请重新读取状态并核验来源。"})


@router.get("/config")
async def get_config():
    return config_response(str(require_current_user().id))


@router.patch("/config")
async def patch_config(body: Preferences):
    owner = str(require_current_user().id)
    current = user_memory_config(get_app_config().memory, owner)
    updates = body.model_dump(exclude_none=True, exclude_unset=True)
    flags = {key: value for key, value in updates.items() if key not in {"enabled", "injection_enabled"}}
    try:
        engineering = MemoryEngineeringConfig.model_validate({**current.engineering.model_dump(), **flags})
    except ValueError as exc:
        raise HTTPException(422, "需先启用可靠归档，再启用召回、休眠和后台整理。") from exc
    preferences = {key: updates[key] for key in ("enabled", "injection_enabled") if key in updates}
    preferences["engineering"] = {key: getattr(engineering, key) for key in flags}
    # First revoke every in-flight candidate/cursor. A failed preference write is
    # conservative: the old setting remains, but old attempts cannot commit.
    async with factory()() as session:
        await session.execute(update(MemoryScopeRow).where(MemoryScopeRow.owner == owner)
            .values(epoch=MemoryScopeRow.epoch+1, index_revision=MemoryScopeRow.index_revision+1))
        await session.commit()
    try:
        set_user_memory_preferences(owner, preferences, engineering_base=get_app_config().memory.engineering)
    except ValueError as exc:
        raise HTTPException(422, "设置已变化，请重新读取并检查归档前置条件。") from exc
    return config_response(owner)


@router.get("/scopes")
async def scopes():
    owner = str(require_current_user().id)
    items = []
    async with factory()() as session:
        rows = list((await session.scalars(select(MemoryScopeRow).where(MemoryScopeRow.owner == owner,
            MemoryScopeRow.deleted.is_(False)).order_by(MemoryScopeRow.resource_id))).all())
        for row in rows:
            thread_id = await session.scalar(select(MemoryArchiveRow.thread_id).where(MemoryArchiveRow.scope_id == row.scope_id,
                MemoryArchiveRow.deleted.is_(False)).order_by(MemoryArchiveRow.recorded_at.desc()).limit(1))
            if not thread_id:
                thread_id = await session.scalar(select(MemoryTaskRow.thread_id).where(MemoryTaskRow.scope_id == row.scope_id)
                    .order_by(MemoryTaskRow.task_seq.desc()).limit(1))
            if not thread_id:
                continue
            thread = await session.get(ThreadMetaRow, thread_id)
            if thread is None or thread.user_id != owner:
                continue
            service = MemoryService(factory(), owner=owner, project_id=row.resource_id if row.kind == "project" else "",
                thread_id=thread_id, config=get_app_config().memory)
            try:
                await service.policy.check(session)
            except MemoryError:
                continue
            items.append({"scope_id": row.scope_id, "thread_id": thread_id,
                "label": ("项目 · " if row.kind == "project" else "独立对话 · ") + (thread.display_name or "未命名对话")})
    return {"items": items}


@router.get("/threads/{thread_id}/status")
async def status(thread_id: str):
    service = await service_for(thread_id)
    try:
        return await service.status()
    except MemoryError as exc:
        raise http_error(exc) from exc


@router.post("/threads/{thread_id}/dream")
async def dream(thread_id: str):
    service = await service_for(thread_id)
    try:
        return {"job_id": await service.dream()}
    except MemoryError as exc:
        raise http_error(exc) from exc


@router.post("/threads/{thread_id}/rebuild-index")
async def rebuild_index(thread_id: str):
    service = await service_for(thread_id)
    try:
        return {"index_revision": await service.rebuild_index()}
    except MemoryError as exc:
        raise http_error(exc) from exc


@router.post("/threads/{thread_id}/jobs/{job_id}/decision")
async def job_decision(thread_id: str, job_id: str, body: JobDecision):
    service = await service_for(thread_id)
    try:
        if body.candidates is not None:
            if body.reject or body.expected_generation is None:
                raise MemoryError("INVALID_ARGUMENT")
            from datetime import timedelta

            from app.ndt.memory.models import MemoryJobRow
            from app.ndt.memory.service import db_now, iso
            async with service.transaction(writing=True) as (session, scope):
                job = await session.get(MemoryJobRow, job_id)
                if job is None or job.scope_id != service.scope_id:
                    raise MemoryError("NOT_FOUND_OR_FORBIDDEN")
                if job.generation != body.expected_generation or job.state not in {"needs_review", "dead_letter"}:
                    raise MemoryError("VERSION_CONFLICT")
                await service.policy.sources(session, job.manifest["batches"])
                job.state, job.generation, job.epoch = "running", job.generation+1, scope.epoch
                job.lease_until = iso(await db_now(session) + timedelta(seconds=service.config.engineering.lease_seconds))
                claim = {"job_id": job_id, "generation": job.generation, "epoch": scope.epoch}
            if not await service.finish(claim, body.candidates.model_dump()):
                raise MemoryError("VERSION_CONFLICT")
        else:
            await service.retry_job(job_id, reject=body.reject)
        return {"ok": True}
    except MemoryError as exc:
        raise http_error(exc) from exc


@router.post("/threads/{thread_id}/search")
async def search(thread_id: str, body: SearchRequest):
    service = await service_for(thread_id)
    from uuid import uuid4
    return await service.call(body, request_id=uuid4().hex)


@router.post("/threads/{thread_id}/get")
async def get_memory(thread_id: str, body: GetRequest):
    service = await service_for(thread_id)
    from uuid import uuid4
    return await service.call(body.variant(), request_id=uuid4().hex)


@router.post("/threads/{thread_id}/rollback")
async def rollback(thread_id: str, body: Rollback):
    service = await service_for(thread_id)
    try:
        return {"change_id": await service.rollback(body.change_id, body.expected_revision)}
    except MemoryError as exc:
        raise http_error(exc) from exc


@router.post("/threads/{thread_id}/tasks/{task_id}/retry-archive")
async def retry_archive(thread_id: str, task_id: str, request: Request):
    service = await service_for(thread_id)
    async with service.transaction() as (session, scope):
        task = await session.get(MemoryTaskRow, (service.scope_id, task_id))
        if not task or task.thread_id != thread_id or not task.recovery_manifest:
            raise HTTPException(404, "没有可恢复的归档材料。")
        manifest = task.recovery_manifest
        service.logical_task_id, service.task_seq = task.logical_task_id, task.task_seq
    checkpointer = getattr(request.app.state, "checkpointer", None)
    checkpoint = await checkpointer.aget_tuple({"configurable": {"thread_id": thread_id}}) if checkpointer else None
    from langchain_core.messages import convert_to_messages
    messages = convert_to_messages(checkpoint.checkpoint.get("channel_values", {}).get("messages", [])) if checkpoint else []
    messages = [message for message in messages if message.id in manifest["message_ids"]]
    order = {identity: index for index, identity in enumerate(manifest["message_ids"])}
    messages.sort(key=lambda message: order[message.id])
    if digest(archive_payload(messages)) != manifest["content_hash"]:
        raise HTTPException(409, "原检查点材料缺失或已变化，无法恢复该批次；未使用其他消息替代。")
    try:
        receipt = await service.archive(messages)
        await service.set_status("ready", "saved")
        return {"ok": True, "receipt": receipt}
    except MemoryError as exc:
        raise http_error(exc) from exc
