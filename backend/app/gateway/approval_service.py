"""Durable NDT continuations; HTTP decisions cannot supply executable commands."""

import asyncio
import copy
from dataclasses import replace

from fastapi import HTTPException
from langgraph.types import Command

from app.gateway.deps import get_run_context, get_run_manager, get_stream_bridge
from app.ndt.approval_store import ApprovalStore
from app.ndt.approvals import ApprovalRuntime, public_approval
from deerflow.persistence.engine import get_session_factory
from deerflow.runtime import RunStatus, run_agent


def approval_store(record, project_id):
    sf = get_session_factory()
    if sf is None or not record.user_id:
        raise HTTPException(503, "执行授权存储不可用。")
    return ApprovalStore(sf, owner=record.user_id, thread_id=record.thread_id,
                         project_id=project_id, run_id=record.run_id)


async def prepare_controller(record, config, ctx):
    from app.gateway.services import _runtime_container_value
    project_id = _runtime_container_value(config, "project_id")
    config["recursion_limit"] = ctx.app_config.subagents.approvals.graph_recursion_limit
    controller = ApprovalRuntime(approval_store(record, project_id), config=config, app_config=ctx.app_config)
    await controller.initialize()
    return replace(ctx, execution_controller=controller)


async def scoped_store(record):
    from sqlalchemy import select

    from app.ndt.models import NdtExecutionSnapshotRow
    sf = get_session_factory()
    if sf is None:
        raise HTTPException(503, "执行授权存储不可用。")
    async with sf() as session:
        row = await session.scalar(select(NdtExecutionSnapshotRow).where(
            NdtExecutionSnapshotRow.run_id == record.run_id,
            NdtExecutionSnapshotRow.owner_user_id == record.user_id,
            NdtExecutionSnapshotRow.thread_id == record.thread_id))
        if row is None:
            raise HTTPException(404, "该运行没有阶段授权记录。")
        return approval_store(record, row.project_id)


async def cancel_execution(record, request, *, action):
    manager = get_run_manager(request)
    await manager.adopt_waiting(record)
    cancelled = await manager.cancel(record.run_id, action=action)
    if cancelled and record.assistant_id == "ndt":
        try:
            store = await scoped_store(record)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
        else:
            saved = await store.snapshot()
            await store.cancel()
            saved["runtime"]["stopped"] = True
            await store.save(config=saved["config"], runtime=saved["runtime"], state="interrupted")
        await get_run_context(request).thread_store.update_status(record.thread_id, "interrupted")
    return cancelled


async def validate_pending_proposal(record, store, approval_id, ctx):
    from app.gateway.routers.ndt_datasets import get_dataset_service
    from app.ndt.approval_store import ApprovalConflict
    from app.ndt.approvals import ChildExecution, policy_digest
    from app.ndt.tools import NdtTools
    row = await store.get(approval_id)
    if row["state"] != "pending":
        return
    binding = row["proposal"]["binding"]
    stale = binding.get("policy_hash") != policy_digest(ctx.app_config)
    if binding.get("operation") != "stage_continue":
        saved = await store.snapshot()
        info = saved["runtime"]["children"].get(row["phase_id"])
        if info is None:
            raise ApprovalConflict("原阶段已不可用。")
        controller = ApprovalRuntime(store, config=saved["config"], app_config=ctx.app_config, saved=saved["runtime"])
        operations = NdtTools(get_dataset_service(), store.sf, thread_id=record.thread_id, project_id=store.project_id) if store.project_id else None
        child = ChildExecution(controller, info, operations=operations)
        args = row["proposal"]["arguments"]
        tool_name = "ndt_action" if "action" in args else row["proposal"]["operation"]
        stale = stale or await child.binding({"name": tool_name, "args": args}) != binding
    if stale:
        new_proposal = copy.deepcopy(row["proposal"])
        if binding.get("operation") == "stage_continue":
            new_proposal["binding"]["policy_hash"] = policy_digest(ctx.app_config)
        else:
            new_proposal["binding"] = await child.binding({"name": tool_name, "args": args})
            if new_proposal["binding"].get("resource_unavailable"):
                new_proposal["reason_code"] = "resource_changed"
                new_proposal["reason"] = "原操作所需的资源已不可用，请调整方案或停止交付。"
                new_proposal["resources"] = new_proposal["binding"]["display"]
                new_proposal["options"] = [item for item in new_proposal["options"] if item["id"] in {"adjust", "stop"}]
        await store.replace_pending(row, new_proposal)
        raise ApprovalConflict("资源或执行配置已变化，已生成新的申请，请重新确认。")


async def recover_decided_approvals(app):
    """Recover the decision/continuation crash window without approving anything."""
    import logging

    from fastapi import Request
    from sqlalchemy import select

    from app.gateway.deps import get_local_provider
    from app.ndt.models import NdtExecutionSnapshotRow
    from deerflow.runtime.user_context import reset_current_user, set_current_user
    sf = get_session_factory()
    if sf is None:
        return
    async with sf() as session:
        saved = list((await session.scalars(select(NdtExecutionSnapshotRow).where(
            NdtExecutionSnapshotRow.state == "waiting_approval"))).all())
    for snapshot in saved:
        token = None
        try:
            user = await get_local_provider().get_user(snapshot.owner_user_id)
            if user is None:
                continue
            token = set_current_user(user)
            record = await app.state.run_manager.get(snapshot.run_id, user_id=snapshot.owner_user_id)
            if record is None or record.status == RunStatus.interrupted:
                continue
            # Runtime startup may have marked a continuation claimed just before
            # the crash as orphaned. The durable paused snapshot takes priority.
            record.status = RunStatus.waiting_approval
            await app.state.run_manager.adopt_waiting(record)
            await app.state.run_manager.set_status(record.run_id, RunStatus.waiting_approval)
            request = Request({"type": "http", "app": app, "headers": []})
            request.state.user = user
            store = approval_store(record, snapshot.project_id)
            rows = await store.list()
            if rows and all(row["state"] != "pending" for row in rows) and any(row["state"] == "decided" for row in rows):
                await resume_authorized(record, request, store)
        except Exception:
            logging.getLogger(__name__).exception("Cannot recover approved NDT run %s", snapshot.run_id)
        finally:
            if token is not None:
                reset_current_user(token)


async def resume_authorized(record, request, store):
    """One Gateway worker owns the claim; committed decisions survive restart."""
    from app.gateway.services import resolve_agent_factory, validate_ndt_run
    run_mgr, bridge, ctx = get_run_manager(request), get_stream_bridge(request), get_run_context(request)
    if record.task is not None and not record.task.done():
        await asyncio.shield(record.task)
    rows = await store.list()
    if any(row["state"] == "pending" for row in rows):
        return {"status": record.status.value, "cursor": record.resume_cursor}
    saved = await store.snapshot()
    if saved is None or saved["state"] not in {"waiting_approval", "pending"}:
        return {"status": record.status.value, "cursor": record.resume_cursor}
    config = copy.deepcopy(saved["config"])
    existing = await ctx.thread_store.get(record.thread_id)
    await validate_ndt_run(record.thread_id, existing, "ndt", config, record.metadata)
    controller = ApprovalRuntime(store, config=config, app_config=ctx.app_config, saved=saved["runtime"])
    await controller.refresh()
    if any(row["state"] == "decided" and row["decision"]["option_id"] == "stop" for row in rows):
        controller.state["stopped"] = True
    if not await run_mgr.claim_resume(record):
        return {"status": record.status.value, "cursor": record.resume_cursor}
    # There is no await between creating the task and installing it on the
    # claimed record. A second decision cannot start another continuation.
    try:
        record = await run_mgr.get(record.run_id, user_id=record.user_id)
        cursor = await bridge.begin_segment(record.run_id)
    except BaseException:
        await asyncio.shield(run_mgr.set_status(record.run_id, RunStatus.waiting_approval))
        raise
    record.resume_cursor = cursor
    record.task = asyncio.create_task(run_agent(
        bridge, run_mgr, record, ctx=replace(ctx, execution_controller=controller),
        agent_factory=resolve_agent_factory("ndt", config=config),
        graph_input=Command(resume={"run_id": record.run_id}), config=config,
        stream_modes=["values", "messages", "updates", "custom"], stream_subgraphs=True))
    await bridge.publish(record.run_id, "approval", {"run_id": record.run_id,
        "approvals": [public_approval(row) for row in rows], "status": "pending"})
    return {"status": "pending", "cursor": cursor}


async def resume_delivery(record, request, store):
    """Explicitly retry only the failed final model node of the latest run."""
    from app.gateway.services import resolve_agent_factory, validate_ndt_run
    from app.ndt.approval_store import ApprovalConflict
    from app.ndt.approvals import policy_digest

    manager, bridge, ctx = get_run_manager(request), get_stream_bridge(request), get_run_context(request)
    if record.status != RunStatus.error:
        return {"status": record.status.value, "cursor": record.resume_cursor}
    if record.task is not None and not record.task.done():
        raise ApprovalConflict("原运行仍在收尾，请稍后接续。")
    saved = await store.snapshot()
    runtime = saved["runtime"] if saved else {}
    if (not saved or saved["state"] != "error" or not runtime.get("delivery_checkpoint")
            or runtime.get("stopped") or runtime.get("delivery_policy") != policy_digest(ctx.app_config)
            or any(row["state"] == "pending" for row in await store.list())
            or not await store.delivery_calls_settled(runtime.get("plans", {}).values())):
        raise ApprovalConflict("该运行没有可安全接续的最终回复检查点。已保存成果仍可在成果区查看。")
    if ctx.checkpointer is None:
        raise ApprovalConflict("执行检查点不可用。")
    latest = await ctx.checkpointer.aget_tuple({"configurable": {"thread_id": record.thread_id, "checkpoint_ns": ""}})
    if latest is None or latest.config["configurable"]["checkpoint_id"] != runtime["delivery_checkpoint"]:
        raise ApprovalConflict("对话已继续或检查点已变化，不能接续旧运行。")
    config = copy.deepcopy(saved["config"])
    await validate_ndt_run(record.thread_id, await ctx.thread_store.get(record.thread_id), "ndt", config, record.metadata)
    controller = ApprovalRuntime(store, config=config, app_config=ctx.app_config, saved=runtime)
    controller.state["delivery_only"] = True
    await controller.refresh()
    if not await manager.claim_resume(record, expected_status=RunStatus.error):
        raise ApprovalConflict("该运行已被接续，或对话已有更新的运行。")
    try:
        record = await manager.get(record.run_id, user_id=record.user_id)
        cursor = await bridge.begin_segment(record.run_id)
    except BaseException:
        await asyncio.shield(manager.set_status(record.run_id, RunStatus.error))
        raise
    record.resume_cursor = cursor
    record.task = asyncio.create_task(run_agent(
        bridge, manager, record, ctx=replace(ctx, execution_controller=controller),
        agent_factory=resolve_agent_factory("ndt", config=config), graph_input=None, config=config,
        stream_modes=["values", "messages", "updates", "custom"], stream_subgraphs=True))
    return {"status": "pending", "cursor": cursor}
