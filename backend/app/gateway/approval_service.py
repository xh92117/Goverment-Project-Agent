"""Durable NDT continuations; HTTP decisions cannot supply executable commands."""

import asyncio
import copy
import logging
from dataclasses import replace

from fastapi import HTTPException
from langgraph.types import Command
from pydantic import ValidationError

from app.gateway.deps import get_run_context, get_run_manager, get_stream_bridge
from app.ndt.approval_store import ApprovalConflict, ApprovalStore, has_stop_decision
from app.ndt.approvals import ApprovalRuntime, delivery_handoffs_settled, policy_digest, public_approval
from deerflow.persistence.engine import get_session_factory
from deerflow.runtime import RunStatus, run_agent

logger = logging.getLogger(__name__)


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
        project_id = await session.scalar(select(NdtExecutionSnapshotRow.project_id).where(
            NdtExecutionSnapshotRow.run_id == record.run_id,
            NdtExecutionSnapshotRow.owner_user_id == record.user_id,
            NdtExecutionSnapshotRow.thread_id == record.thread_id))
        if project_id is None:
            raise HTTPException(404, "该运行没有阶段授权记录。")
        return approval_store(record, project_id)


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
    from app.ndt.report_sources import ReportAnalysisSource
    from app.ndt.tools import NdtTools
    row = await store.get(approval_id)
    if row["state"] != "pending":
        return
    binding = row["proposal"]["binding"]
    stale = binding.get("policy_hash") != policy_digest(ctx.app_config)
    budget_operation = binding.get("operation") in {"stage_continue", "tool_allowance"}
    if not budget_operation:
        saved = await store.snapshot()
        info = saved["runtime"]["children"].get(row["phase_id"])
        if info is None:
            raise ApprovalConflict("原阶段已不可用。")
        controller = ApprovalRuntime(store, config=saved["config"], app_config=ctx.app_config, saved=saved["runtime"])
        role = info.get("expert_role")
        contract = info.get("acceptance") or {}
        if not role and contract:
            node = await store.assigned_plan_node(row["phase_id"], set(saved["runtime"].get("plans", {}).values()))
            if node is not None:
                role, contract = node["worker"], node
        assigned = contract.get("required_operations", (info.get("review_scope") or {}).get("write_operations", ()))
        source_data = contract.get("report_source")
        assignment_source = (info.get("review_scope") or {}).get("report_source")
        source_changed = source_data != assignment_source or source_data != binding.get("report_source")
        try:
            source = ReportAnalysisSource.model_validate(source_data) if source_data is not None else None
        except ValidationError:
            source, source_changed = None, True
        operations = NdtTools(get_dataset_service(), store.sf, thread_id=record.thread_id, project_id=store.project_id,
                              expert_role=None if role == "temporary" else role, assigned_operations=assigned,
                              preview_only=bool(info.get("document_preview")), assigned_report_source=source) if store.project_id else None
        child = ChildExecution(controller, info, operations=operations)
        args = row["proposal"]["arguments"]
        tool_name = "ndt_action" if "action" in args else row["proposal"]["operation"]
        if tool_name == "ndt_action" and operations is not None:
            try:
                if source_changed:
                    raise PermissionError("原委派绑定的分析结果已变化。")
                await operations.check_action_permissions(args["action"])
            except PermissionError:
                # Preserve the ability to stop or return this old proposal to the lead.
                proposal = copy.deepcopy(row["proposal"])
                options = [option for option in proposal["options"] if option["id"] in {"adjust", "stop"}]
                if options != proposal["options"]:
                    proposal.update(reason_code="assignment_scope_changed", reason="该操作超出本次委派范围，请调整任务或停止。", options=options)
                    await store.replace_pending(row, proposal)
                    raise ApprovalConflict(proposal["reason"])
                return
        stale = stale or await child.binding({"name": tool_name, "args": args}) != binding
    if stale:
        new_proposal = copy.deepcopy(row["proposal"])
        if budget_operation:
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
            if has_stop_decision(rows) or (all(row["state"] != "pending" for row in rows)
                    and any(row["state"] == "decided" for row in rows)):
                await resume_authorized(record, request, store)
        except Exception:
            logger.exception("Cannot recover approved NDT run %s", snapshot.run_id)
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
    if has_stop_decision(rows) and any(row["state"] == "pending" for row in rows):
        await store.cancel_stopped_pending()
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


async def _delivery_snapshot(record, ctx, store):
    if record.task is not None and not record.task.done():
        raise ApprovalConflict("原运行仍在收尾，请稍后接续。")
    saved = await store.snapshot()
    runtime = saved["runtime"] if saved else {}
    if (not saved or saved["state"] != "error" or not runtime.get("delivery_checkpoint")
            or runtime.get("stopped") or runtime.get("delivery_policy") != policy_digest(ctx.app_config)
            or not await delivery_handoffs_settled(runtime, store)):
        raise ApprovalConflict("该运行没有可安全接续的最终回复检查点。已保存成果仍可在成果区查看。")
    approvals = await store.list()
    if has_stop_decision(approvals) or any(row["state"] == "pending" for row in approvals):
        raise ApprovalConflict("原运行已停止或仍有审批待处理，无法接续最终回复。")
    lead = runtime.get("lead") or {}
    research = runtime.get("research") or {}
    if (lead.get("lease_calls") == 0 or lead.get("model_calls", 0) >= ctx.app_config.subagents.approvals.max_model_calls_per_phase
            or research.get("model_calls", 0) >= ctx.app_config.subagents.research.max_model_calls):
        raise ApprovalConflict("原运行的模型调用额度已用完。")
    if ctx.checkpointer is None:
        raise ApprovalConflict("执行检查点不可用。")
    latest = await ctx.checkpointer.aget_tuple({"configurable": {"thread_id": record.thread_id, "checkpoint_ns": ""}})
    if latest is None or latest.config.get("configurable", {}).get("checkpoint_id") != runtime["delivery_checkpoint"]:
        raise ApprovalConflict("对话已继续或检查点已变化，不能接续旧运行。")
    return saved


async def can_resume_delivery(record, request):
    if record.assistant_id != "ndt" or record.status != RunStatus.error:
        return False
    try:
        await _delivery_snapshot(record, get_run_context(request), await scoped_store(record))
        return True
    except (ApprovalConflict, HTTPException):
        return False
    except Exception:
        logger.debug("Could not check final delivery recovery for %s", record.run_id, exc_info=True)
        return False


async def resume_delivery(record, request, store):
    """Explicitly retry only the failed final model node of the latest run."""
    from app.gateway.services import resolve_agent_factory, validate_ndt_run

    manager, bridge, ctx = get_run_manager(request), get_stream_bridge(request), get_run_context(request)
    if record.status != RunStatus.error:
        return {"status": record.status.value, "cursor": record.resume_cursor}
    saved = await _delivery_snapshot(record, ctx, store)
    runtime = saved["runtime"]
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
