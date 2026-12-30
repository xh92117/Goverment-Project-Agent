"""Durable NDT continuations; HTTP decisions cannot supply executable commands."""

import asyncio
import copy
import logging
from dataclasses import replace

from fastapi import HTTPException
from langchain_core.messages import HumanMessage
from langchain_core.messages.utils import convert_to_messages
from langgraph.types import Command
from pydantic import ValidationError

from app.ndt.tool_protocol import action_of, proposal_tool
from deerflow.tools.ndt_protocol import NATIVE_MESSAGES
from app.gateway.deps import get_run_context, get_run_manager, get_stream_bridge
from app.ndt.approval_store import ApprovalConflict, ApprovalStore, has_stop_decision
from app.ndt.approvals import ApprovalRuntime, delivery_handoffs_settled, policy_digest, public_approval
from app.ndt.task_authorization import build_task_policy, public_task_policy, request_reference, validate_task_policy
from deerflow.persistence.engine import get_session_factory
from deerflow.runtime import RunStatus, run_agent
from deerflow.runtime.runs.delivery import get_delivery

logger = logging.getLogger(__name__)


def request_principal(request, thread_id):
    """Read only identity authenticated by the HTTP boundary, never run config."""
    from app.gateway.internal_auth import INTERNAL_CHANNELS_CALLER, check_internal_principal, internal_credential_epoch
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(401, "任务执行需要已验证的身份。")
    kind = getattr(request.state, "ndt_auth_kind", "local")
    if kind == "internal_channels" and getattr(request.state, "internal_caller", None) == INTERNAL_CHANNELS_CALLER:
        principal = {"kind": "internal_channels", "token_epoch": internal_credential_epoch(),
                     "caller": INTERNAL_CHANNELS_CALLER, "ingress": request.url.path.rsplit("/", 1)[-1]}
        check_internal_principal(principal, owner=str(user.id), thread_id=thread_id)
        return principal
    if kind != "local" or getattr(request.state, "internal_caller", None) is not None:
        raise HTTPException(401, "任务执行身份来源不一致。")
    epoch = getattr(user, "token_version", None)
    if type(epoch) is not int or epoch < 0:
        raise HTTPException(401, "任务执行身份缺少有效会话版本。")
    return {"kind": "local", "token_epoch": epoch}


def _record_request_reference(record):
    try:
        messages = convert_to_messages(record.kwargs["input"]["messages"])
        if len(messages) != 1 or not isinstance(messages[0], HumanMessage):
            raise ValueError("Invalid saved request")
        return request_reference(messages[0])
    except (KeyError, TypeError, ValueError) as exc:
        raise ApprovalConflict("原任务请求引用不可用，未继续执行。") from exc


def _saved_task_policy(record, store, runtime):
    if "task_policy" not in runtime:
        if "ndt_task_policy" in record.metadata:
            raise ApprovalConflict("任务授权快照缺失，未继续执行。")
        return None
    try:
        policy = validate_task_policy(runtime["task_policy"], owner=store.owner, thread_id=store.thread_id,
                                      project_id=store.project_id, run_id=store.run_id,
                                      request_ref=_record_request_reference(record))
        if "ndt_task_policy" in record.metadata:
            marker = record.metadata["ndt_task_policy"]
            if (not isinstance(marker, dict) or set(marker) != {"version", "revision"}
                    or any(type(marker[key]) is not int for key in ("version", "revision"))
                    or marker != public_task_policy(policy)):
                raise ValueError("Task policy marker does not match its saved policy")
        return policy
    except (TypeError, ValueError) as exc:
        raise ApprovalConflict("任务授权版本或绑定无效，未继续执行。") from exc


def principal_check_for(record, store):
    """Inject a live identity reader without serializing a callable or credential."""
    async def check(policy):
        from app.gateway.deps import get_local_provider
        from app.gateway.internal_auth import check_internal_principal
        try:
            if policy is not None:
                policy = validate_task_policy(policy, owner=store.owner, thread_id=store.thread_id,
                                              project_id=store.project_id, run_id=store.run_id,
                                              request_ref=_record_request_reference(record))
                principal = policy["principal"]
                if principal["kind"] == "internal_channels":
                    return check_internal_principal(principal, owner=store.owner, thread_id=store.thread_id)
            else:
                principal = None  # Legacy cannot invent a credential epoch or internal identity.
            user = await get_local_provider().get_user(store.owner)
            if (user is None or str(user.id) != store.owner
                    or (principal is not None and user.token_version != principal["token_epoch"])):
                raise PermissionError("Execution identity was revoked")
            return user
        except Exception as exc:
            raise PermissionError("任务执行身份已失效或暂不可验证，未执行新操作。") from exc
    return check


def _task_contract_version(record):
    if "ndt_task_contract" not in record.metadata:
        return None
    marker = record.metadata["ndt_task_contract"]
    if (not isinstance(marker, dict) or set(marker) != {"version"}
            or type(marker["version"]) is not int or marker["version"] != 1):
        raise ApprovalConflict("任务协作协议不可用，不能按旧运行恢复。")
    return 1


async def _restore_controller(record, store, config, ctx, runtime):
    from app.gateway.services import clean_task_policy_controls
    policy = _saved_task_policy(record, store, runtime)
    contract_version = _task_contract_version(record)
    if contract_version is not None or "task_contract" in runtime:
        from app.ndt.task_contract import validate_task_contract
        if contract_version is None:
            raise ApprovalConflict("任务协作协议不可用，不能按旧运行恢复。")
        validate_task_contract(runtime.get("task_contract"), policy)
    check = principal_check_for(record, store)
    try:
        await check(policy)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    return ApprovalRuntime(store, config=clean_task_policy_controls(config), app_config=ctx.app_config,
                           saved=runtime, principal_check=check)


def approval_store(record, project_id):
    sf = get_session_factory()
    if sf is None or not record.user_id:
        raise HTTPException(503, "执行授权存储不可用。")
    return ApprovalStore(sf, owner=record.user_id, thread_id=record.thread_id,
                         project_id=project_id, run_id=record.run_id)


async def prepare_controller(record, config, ctx, *, request_message, principal):
    from app.gateway.services import _runtime_container_value
    project_id = _runtime_container_value(config, "project_id")
    config["recursion_limit"] = ctx.app_config.subagents.approvals.graph_recursion_limit
    store = approval_store(record, project_id)
    policy = build_task_policy(owner=store.owner, thread_id=store.thread_id, project_id=project_id,
                               run_id=store.run_id, request_message=request_message, principal=principal,
                               preview_only=bool(_runtime_container_value(config, "ndt_document_preview")))
    if public_task_policy(policy) != record.metadata.get("ndt_task_policy"):
        raise ApprovalConflict("任务授权初始化不一致。")
    check = principal_check_for(record, store)
    try:
        await check(policy)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    contract = None
    if _task_contract_version(record) is not None:
        from app.ndt.conversation_files import describe_conversation_inputs
        from app.ndt.task_contract import build_task_contract
        unavailable = []
        inputs = await asyncio.to_thread(describe_conversation_inputs, owner=store.owner, thread_id=store.thread_id,
            request_ref=policy["request_ref"], files=request_message.additional_kwargs.get("files", []), unavailable=unavailable)
        contract = build_task_contract(policy, inputs=inputs, input_gaps=unavailable)
    controller = ApprovalRuntime(store, config=config, app_config=ctx.app_config,
                                 task_policy=policy, principal_check=check, task_contract=contract)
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
    stop_error = None
    if record.assistant_id == "ndt" and record.status in {RunStatus.pending, RunStatus.running, RunStatus.waiting_approval, RunStatus.interrupted}:
        try:
            store = await scoped_store(record)
            await store.request_stop()
        except HTTPException as exc:
            if exc.status_code != 404:
                stop_error = exc
        except BaseException as exc:
            stop_error = exc
    # Even if durable stop is unavailable, always cancel the active local worker.
    cancelled = await asyncio.shield(manager.cancel(record.run_id, action=action))
    if cancelled and record.assistant_id == "ndt":
        await get_run_context(request).thread_store.update_status(record.thread_id, "interrupted", user_id=record.user_id)
    if stop_error is not None:
        if not isinstance(stop_error, Exception):
            raise stop_error
        logger.error("NDT durable stop unavailable run_id=%s", record.run_id)
        raise HTTPException(503, "停止意图暂未确认保存；已发出本机取消请求，独立执行器的停止状态未知，请核对任务状态。") from stop_error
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
    saved = await store.snapshot()
    controller = await _restore_controller(record, store, saved["config"], ctx, saved["runtime"])
    if not budget_operation:
        info = saved["runtime"]["children"].get(row["phase_id"])
        if info is None:
            raise ApprovalConflict("原阶段已不可用。")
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
        tool_name = proposal_tool(row["proposal"])
        if tool_name in NATIVE_MESSAGES and operations is not None:
            try:
                if source_changed:
                    raise PermissionError("原委派绑定的分析结果已变化。")
                await operations.check_action_permissions(action_of({"name": tool_name, "args": args}))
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
            record = await app.state.run_manager.get(snapshot.run_id, user_id=snapshot.owner_user_id)
            if record is None:
                continue
            if get_delivery(record.metadata) is not None:
                record = await app.state.run_manager.reconcile_delivery(record, app.state.run_event_store)
            delivery = get_delivery(record.metadata)
            if delivery and delivery["state"] == "unknown":
                continue  # An unreadable final journal cannot authorize replay of an old pause.
            if (record.status in {RunStatus.success, RunStatus.interrupted, RunStatus.timeout}
                    or (record.status == RunStatus.error and delivery and delivery.get("state") == "persisted")):
                continue
            store = approval_store(record, snapshot.project_id)
            rows = await store.list()
            request = Request({"type": "http", "app": app, "headers": []})
            if has_stop_decision(rows):
                record.status = RunStatus.waiting_approval
                await cancel_execution(record, request, action="interrupt")
                continue
            policy = _saved_task_policy(record, store, snapshot.runtime_json)
            user = await principal_check_for(record, store)(policy)
            token = set_current_user(user)
            # Runtime startup may have marked a continuation claimed just before
            # the crash as orphaned. The durable paused snapshot takes priority.
            record.status = RunStatus.waiting_approval
            await app.state.run_manager.adopt_waiting(record)
            await app.state.run_manager.set_status(record.run_id, RunStatus.waiting_approval)
            request.state.user = user
            if (all(row["state"] != "pending" for row in rows)
                    and any(row["state"] == "decided" for row in rows)):
                await resume_authorized(record, request, store)
        except Exception:
            logger.exception("Cannot recover approved NDT run %s", snapshot.run_id)
        finally:
            if token is not None:
                reset_current_user(token)


async def recover_orphaned_deliveries(app):
    """Finish unrecovered startup orphans without executing models or tools."""
    orphans = getattr(app.state, "recovered_runs", ())
    if not orphans:
        return
    manager = app.state.run_manager
    for orphan in orphans:
        try:
            record = await manager.get(orphan.run_id, user_id=orphan.user_id)
            if (record is None or record.assistant_id != "ndt" or record.status != RunStatus.error
                    or (record.task is not None and not record.task.done())):
                continue
            delivery = get_delivery(record.metadata)
            if not delivery or delivery.get("state") == "persisted":
                continue
            await manager.finalize_delivery(record, app.state.run_event_store,
                                            status=RunStatus.error, reason="process_restarted")
        except Exception:
            logger.exception("Cannot finish orphaned NDT delivery for %s", orphan.run_id)


async def resume_authorized(record, request, store):
    """One Gateway worker owns the claim; committed decisions survive restart."""
    from app.gateway.services import clean_task_policy_controls, finish_unstarted_stream, resolve_agent_factory, validate_ndt_run
    run_mgr, bridge, ctx = get_run_manager(request), get_stream_bridge(request), get_run_context(request)
    rows = await store.list()
    if not has_stop_decision(rows) and record.task is not None and not record.task.done():
        await asyncio.shield(record.task)
        rows = await store.list()
    if has_stop_decision(rows):
        await cancel_execution(record, request, action="interrupt")
        await finish_unstarted_stream(bridge, record)
        return {"status": record.status.value, "cursor": record.resume_cursor}
    if any(row["state"] == "pending" for row in rows):
        return {"status": record.status.value, "cursor": record.resume_cursor}
    saved = await store.snapshot()
    if saved is None or saved["state"] not in {"waiting_approval", "pending"}:
        return {"status": record.status.value, "cursor": record.resume_cursor}
    config = clean_task_policy_controls(saved["config"])
    existing = await ctx.thread_store.get(record.thread_id)
    await validate_ndt_run(record.thread_id, existing, "ndt", config, record.metadata)
    controller = await _restore_controller(record, store, config, ctx, saved["runtime"])
    await controller.refresh()
    if not await run_mgr.claim_resume(record):
        return {"status": record.status.value, "cursor": record.resume_cursor}
    # Stream setup yields after the claim. The manager checks the claim again
    # when installing the worker, so a concurrent stop remains authoritative.
    try:
        record = await run_mgr.get(record.run_id, user_id=record.user_id)
        cursor = await bridge.begin_segment(record.run_id)
    except BaseException:
        await asyncio.shield(run_mgr.restore_continuation_claim(record, RunStatus.waiting_approval))
        raise
    attached = await run_mgr.attach_continuation(record, lambda: run_agent(
        bridge, run_mgr, record, ctx=replace(ctx, execution_controller=controller),
        agent_factory=resolve_agent_factory("ndt", config=config),
        graph_input=Command(resume={"run_id": record.run_id}), config=config,
        stream_modes=["values", "messages", "updates", "custom"], stream_subgraphs=True))
    if not attached:
        await finish_unstarted_stream(bridge, record)
        return {"status": record.status.value, "cursor": record.resume_cursor}
    record.resume_cursor = cursor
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
    from app.gateway.services import clean_task_policy_controls, finish_unstarted_stream, resolve_agent_factory, validate_ndt_run

    manager, bridge, ctx = get_run_manager(request), get_stream_bridge(request), get_run_context(request)
    if record.status != RunStatus.error:
        return {"status": record.status.value, "cursor": record.resume_cursor}
    saved = await _delivery_snapshot(record, ctx, store)
    runtime = saved["runtime"]
    config = clean_task_policy_controls(saved["config"])
    await validate_ndt_run(record.thread_id, await ctx.thread_store.get(record.thread_id), "ndt", config, record.metadata)
    controller = await _restore_controller(record, store, config, ctx, runtime)
    controller.state["delivery_only"] = True
    await controller.refresh()
    if not await manager.claim_resume(record, expected_status=RunStatus.error):
        raise ApprovalConflict("该运行已被接续，或对话已有更新的运行。")
    try:
        record = await manager.get(record.run_id, user_id=record.user_id)
        cursor = await bridge.begin_segment(record.run_id)
    except BaseException:
        await asyncio.shield(manager.restore_continuation_claim(record, RunStatus.error))
        raise
    attached = await manager.attach_continuation(record, lambda: run_agent(
        bridge, manager, record, ctx=replace(ctx, execution_controller=controller),
        agent_factory=resolve_agent_factory("ndt", config=config), graph_input=None, config=config,
        stream_modes=["values", "messages", "updates", "custom"], stream_subgraphs=True))
    if not attached:
        await finish_unstarted_stream(bridge, record)
        return {"status": record.status.value, "cursor": record.resume_cursor}
    record.resume_cursor = cursor
    return {"status": "pending", "cursor": cursor}
