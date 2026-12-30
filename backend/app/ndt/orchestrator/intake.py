import json
import re
from dataclasses import replace
from functools import partial

from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import ValidationError

from app.ndt.delegation import delegation_effect_unknown
from app.ndt.delivery_goals import (
    USER_SUPPLEMENT,
    assess_request,
    clarification_owners,
    clause_goals,
    local_sources_only,
    resolve_registered_project_specimens,
    standard_candidate_group,
    takeover_reference,
    worker_scope,
)
from app.ndt.document_acceptance import DOCUMENT_BLOCK
from app.ndt.json_utils import canonical_json_hash
from app.ndt.message_inspect import extract_turn_tool_calls
from app.ndt.model_call import select_tools
from app.ndt.orchestrator.history import recover_turn, replay_handoffs, restore_goals
from app.ndt.orchestrator.protocols import IntakeRouteDecision
from app.ndt.plan_handoff import PlanMissingInput, PlanResumeInput
from app.ndt.planning import PlanConflictError, PlanNotFoundError, bind_plan_reply
from app.ndt.schemas import project_registered_inputs
from app.ndt.tool_protocol import action_of
from app.ndt.tools import NdtTools
from app.ndt.web_access import WEB_SEARCH_DISABLED_NOTICE, active_input_fields, answers_clarification, issued_clarification
from deerflow.agents.middlewares.tool_call_metadata import clone_ai_message_with_tool_calls
from deerflow.tools.ndt_protocol import LEAD_MESSAGES


async def bind_registered_specimens(ctx, goals, pinned=None):
    if not any(g.registered_specimen_scope for g in goals):
        return goals
    rows = None
    if isinstance(ctx.operations, NdtTools):
        project = await ctx.operations.authorize()
        rows = project_registered_inputs(project.metadata)["specimen_ids"]["values"]
    return resolve_registered_project_specimens(goals, rows, previously_bound=pinned)


def dispatch_scope(ctx, goals):
    return canonical_json_hash([ctx.user_turn_id, [(g.id, g.text) for g in goals]])


_PLAN_CLARIFICATION = "ndt_plan_clarification"
_PLAN_REVIEW_PENDING = "ndt_plan_review_pending"


def _plan_clarification_reply(messages, user_index):
    reply = messages[user_index]
    if not reply.id:
        return None
    previous = next((i for i in range(user_index - 1, -1, -1)
                     if isinstance(messages[i], HumanMessage) and not messages[i].name), None)
    if previous is None or (issued := issued_clarification(messages[previous + 1:user_index])) is None:
        return None
    issuer, call, shown = issued
    mark = issuer.additional_kwargs.get(_PLAN_CLARIFICATION)
    if (not isinstance(mark, dict) or mark.get("turn") != messages[previous].id
            or not isinstance(mark.get("plan_id"), str) or not re.fullmatch(r"[a-f0-9]{32}", mark["plan_id"])
            or type(mark.get("revision")) is not int or mark["revision"] < 1
            or not call.get("id") or mark.get("call_id") != call["id"] or shown.id != f"clarification:{call['id']}:assistant"
            or mark.get("question") != call["args"].get("question")
            or not answers_clarification(call["args"].get("question", ""), reply.text, call["args"].get("options", ()))):
        return None
    if "coordination_version" in mark:
        if (type(mark["coordination_version"]) is not int or mark["coordination_version"] != 1
                or not isinstance(mark.get("review_id"), str) or not re.fullmatch(r"[a-f0-9]{64}", mark["review_id"])
                or not isinstance(mark.get("recipient_fields"), list) or not mark["recipient_fields"]):
            return mark, None
        from app.ndt.task_authorization import request_reference
        try:
            reference = request_reference(reply)
        except (TypeError, ValueError):
            return mark, None
        value = worker_scope(reply.text)
        if not value.strip() or len(value) > 2000:
            return mark, None
        return mark, {"value": value, "source_message_id": reference["message_id"],
                      "source_message_sha256": reference["sha256"], "question_message_id": shown.id}
    try:
        answer = PlanResumeInput(node_id=mark.get("node_id"), field=mark.get("field"),
                                 value=worker_scope(reply.text), source_message_id=reply.id)
    except ValidationError:
        return mark, None
    return mark, answer


def _pending_plan_inputs(result):
    if result.get("state") != "blocked" or delegation_effect_unknown(result):
        return ()
    handoff = result.get("handoff") or {}
    return tuple(PlanMissingInput.model_validate(row) for row in handoff.get("missing_inputs", ())
                 if row.get("kind") == "user_input")


def _bind_plan_resume_inputs(action, reply, *, record=None):
    if reply is None or reply[1] is None:
        raise ValueError("Use the authenticated question and its actual user reply before supplying a plan input")
    mark, answer = reply
    if mark.get("coordination_version") == 1:
        if record is None or action.get("resume_plan_id") != mark["plan_id"] or action.get("expected_revision") != mark["revision"]:
            raise ValueError("The coordinated reply must be bound to its saved plan revision")
        answers = bind_plan_reply(record, mark, **answer)
        provided = [PlanResumeInput.model_validate(item) for item in action.get("resume_inputs", ())]
        if provided and {(item.node_id, item.field, item.value) for item in provided} != {(item.node_id, item.field, item.value) for item in answers}:
            raise ValueError("The supplied recipients or values do not match the actual shared reply")
        return {**action, "resume_inputs": [item.model_dump(mode="json") for item in answers],
                "expected_revision": record.revision,
                "retry_nodes": list(dict.fromkeys(item.node_id for item in answers))}
    provided = [PlanResumeInput.model_validate(item) for item in action.get("resume_inputs", ())]
    if (action.get("resume_plan_id") != mark["plan_id"] or action.get("expected_revision") != mark["revision"]
            or len(provided) != 1 or any(item.node_id != answer.node_id or item.field != answer.field or item.value != answer.value
                                        for item in provided)):
        raise ValueError("The supplied plan input must match the authenticated field and exact user reply")
    return {**action, "resume_inputs": [answer.model_dump(mode="json")]}


async def check_plan_title(ctx):
    """Only a server-issued plan-title field can trigger this project read."""
    if not (ctx.project_intake and isinstance(ctx.operations, NdtTools) and ctx.clarification_prompts):
        return
    issued = issued_clarification(ctx.request.messages[:ctx.user_index])
    if not issued:
        return
    issuer, call, _ = issued
    mark = issuer.additional_kwargs.get("ndt_plan_title_request")
    if not call.get("id") or mark != call["id"]:
        return
    titles = re.findall(r"《([^《》\n]+)》", ctx.active_inputs[-1])
    if len(titles) != 1:
        return
    title, = titles
    await ctx.operations.authorize()
    heads = await ctx.operations.datasets.projects.list_deliverable_heads(ctx.operations.project_id)
    if not any(row.deliverable_type == "plan" and row.title == title for row in heads):
        answer = f"当前项目未找到标题为「{title}」的已保存检测方案，因此没有可核对的方案版本。"
        return ModelResponse(result=[AIMessage(content=answer, additional_kwargs={"ndt_delivery": {
            "kind": "professional", "engineering_approval": False, "source_call_ids": [], "goals": [
                {"goal_id": "g1", "task": ctx.original_goal, "answer": answer, "status": "gap", "web": False, "source_call_ids": []}]}})])


async def read_turn(ctx):
    ctx.user_index = next(
        (index for index in range(len(ctx.request.messages) - 1, -1, -1)
         if isinstance(ctx.request.messages[index], HumanMessage) and not ctx.request.messages[index].name),
        None,
    )
    if ctx.user_index is None:
        return await ctx.invoke(ctx.request)
    ctx.control = ctx.approval_middleware.control if ctx.approval_middleware is not None else None
    ctx.task_contract = ctx.control.task_contract if ctx.control is not None else None
    ctx.coordination_version = ctx.task_contract["version"] if ctx.task_contract is not None else None
    fields = active_input_fields(ctx.request.messages[:ctx.user_index + 1])
    ctx.active_inputs = tuple(value for _, value in fields)
    ctx.clarification_prompts = tuple(prompt for prompt, _ in fields[1:])
    ctx.original_goal = ctx.active_inputs[0]
    ctx.user_text = USER_SUPPLEMENT.join(ctx.active_inputs)
    ctx.latest_text = ctx.request.messages[ctx.user_index].text
    ctx.plan_input_reply = _plan_clarification_reply(ctx.request.messages, ctx.user_index)
    ctx.user_turn_id = ctx.request.messages[ctx.user_index].id
    ctx.turn = ctx.request.messages[ctx.user_index + 1:]
    # An outer context filter may redact tool contents for the provider. Only
    # authenticate the original checkpoint records from this same human turn.
    original = (ctx.request.state or {}).get("messages", ())
    if ctx.user_turn_id and original is not ctx.request.messages:
        for index in range(len(original) - 1, -1, -1):
            if isinstance(original[index], HumanMessage) and not original[index].name:
                if original[index].id == ctx.user_turn_id:
                    ctx.turn = original[index + 1:]
                break
    if not ctx.turn and (missing := await check_plan_title(ctx)):
        return missing
    ctx.resume(recover_turn(ctx.request.state, ctx.turn, ctx.user_turn_id))
    ctx.delegated_calls = {
        c["id"]: c for c in extract_turn_tool_calls(ctx.turn)
        if c.get("name") in LEAD_MESSAGES and isinstance(c.get("id"), str)
        and action_of(c).get("operation") in {"delegate", "delegate_temporary", "plan"}
    }
    ctx.tool_history = any(isinstance(m, ToolMessage) for m in ctx.turn)
    restored = await restore_goals(
        contract=ctx.task_contract, checkpoint=ctx.checkpoint, user_turn_id=ctx.user_turn_id,
        original_goal=ctx.original_goal, active_inputs=ctx.active_inputs, clarification_prompts=ctx.clarification_prompts,
        bind_registered_specimens=partial(bind_registered_specimens, ctx), delegated_calls=ctx.delegated_calls,
    )
    ctx.goals, ctx.progress = restored.goals, restored.progress
    if restored.unavailable:
        rows = [{"goal_id": g.id, "task": g.text, "answer": g.gap, "status": "gap", "web": g.web,
                 "source_call_ids": []} for g in ctx.goals]
        return ModelResponse(result=[AIMessage(content="\n\n".join(dict.fromkeys(row["answer"] for row in rows)),
            additional_kwargs={"ndt_delivery": {"kind": "professional", "goals": rows, "source_call_ids": [],
                                                "engineering_approval": False}})])
    ctx.scope_key = dispatch_scope(ctx, ctx.goals)
    resolve_scope(ctx)
    return await replay_handoffs(ctx)


def resolve_scope(ctx):
    ctx.supplement_owners = clarification_owners(ctx.goals, ctx.original_goal, ctx.clarification_prompts)
    bindings = {c["id"]: binding for c in extract_turn_tool_calls(ctx.turn)
                if (binding := ctx.dispatches.get(c["id"])) and binding["scope"] == ctx.scope_key}
    ctx.bound_calls = set(bindings)
    ctx.takeovers = {key: item["takeover"] for key, item in bindings.items() if item["takeover"]}
    ctx.current_fact = all(goal.web for goal in ctx.goals)
    ctx.mixed_web = not ctx.current_fact and any(goal.web for goal in ctx.goals)
    ctx.direct_request = all(goal.direct for goal in ctx.goals)
    ctx.local_only = local_sources_only(ctx.user_text)
    ctx.candidate_group = standard_candidate_group(ctx.goals) if isinstance(ctx.operations, NdtTools) and not ctx.operations.preview_only else None
    ctx.goal_clauses = {
        g.id: clause_goals(USER_SUPPLEMENT.join([g.text, *g.worker_context, *(value for value, owners in
            zip(ctx.active_inputs[1:], ctx.supplement_owners) if g.id in owners)]), location=g.constraints.get("location", ()))
        for g in ctx.goals if g.need == "standard" or g.output in {"plan", "report"}}
    if ctx.candidate_group:
        ctx.goal_clauses[ctx.candidate_group.clause_id] = (ctx.candidate_group.clause,)
    ctx.targets = tuple(target for targets in ctx.goal_clauses.values() for target in targets)
    ctx.standard = any(g.need == "standard" for g in ctx.goals)
    ctx.formal_draft = any(g.output in {"plan", "report"} and g.operation in {"create", "update", "preview"} for g in ctx.goals)
    ctx.document_kind = next((g.output for g in ctx.goals if g.output in {"plan", "report"}), None)
    ctx.explicit_lookup = any(g.need in {"standard", "project", "public_source"} for g in ctx.goals)
    ctx.intake = not (ctx.progress or ctx.tool_history or ctx.delegated_calls or ctx.plan_input_reply)
    ctx.intake_retry = ctx.feedback.get("intake", False)
    ctx.review_retry = ctx.feedback.get("review")
    ctx.dispatch_feedback = ctx.feedback.get("dispatch") if isinstance(ctx.feedback.get("dispatch"), str) else None
    if ctx.dispatch_feedback:
        ctx.request = ctx.request.override(messages=[*ctx.request.messages, HumanMessage(name="dispatch_feedback", content=ctx.dispatch_feedback)])
    available = {getattr(t, "name", None) for t in ctx.request.tools}
    ctx.action_available = ctx.delegation_enabled and bool(LEAD_MESSAGES & available)
    # Intake narrows request.tools to route_request. Preserve the original client protocol.
    ctx.legacy_actions = available.intersection(LEAD_MESSAGES) == {"ndt_action"}
    ctx.clarification_allowed = "ask_clarification" in available


async def prepare_intake(ctx):
    approval = ctx.approval_middleware
    can_continue = ((not approval or approval.can_additional_model_call()
                     and approval.phase_info()["model_calls"] + 1 < ctx.control.app_config.subagents.approvals.max_model_calls_per_phase)
                    and (not ctx.research_run or ctx.research_run.can_continue_work()))
    answer = "可留空 answer 进入无工具直答。" if can_continue else "请在本次提交中填写 answer。"
    messages = list(ctx.request.messages)
    if inputs := (ctx.task_contract or {}).get("inputs"):
        # Only opaque references issued for this request may be selected by route_request.
        catalog = [{"input_ref": ref, "filename": source["filename"]} for ref, source in inputs.items()]
        messages.append(HumanMessage(name="input_catalog", content="【服务端输入目录·只读】文件名仅作识别，只将本目标所需的 input_ref 填入 input_refs。\n"
                                     + json.dumps(catalog, ensure_ascii=False)))
    ctx.request = select_tools(ctx.request, tools=[ctx.route_tool], tool_choice=ctx.route_tool.name,
        messages=[*messages, HumanMessage(name="goal_intake", content=
            f"先选择 mode。无需项目、查证、专业判断、额外材料或外部操作的单一普通问答，可用 direct_answer，填写一个 self_contained 的 answer 目标。{answer}"
            "必要信息缺失时用 clarify 并填 question。仅询问既有文稿入口时用 document_help。其他请求用 delegate，只填 goals。"
            "每个独立结果各列一个 outcome，一次提交，填写 outcome_basis、need、output、operation。解读材料、核对标准、起草文稿分别列项，用 depends_on 表达依赖。"
            "来源、引文、输出要求和查法用 source_requirement、citation_requirement、output_requirement、execution_method，只填 role、task、for_goals。"
            "for_goals、depends_on 引用 goals 中从 1 开始的位置。完整覆盖用户原文，句首连接词也须照录在对应 task 中。保留独立分工与依赖。指定资料使用已授权 input_refs，写入仅限用户明确要求，预览用 preview。"
            "查项目记录用 project。运行专业检测分析用 expert/analysis/compute，发布结果用 project/analysis/publish，方案或报告草稿用 plan 或 report 的 preview。"
            "已知事实随对应目标放入 context，不另立目标。禁止转录运行状态。"
            + ("仅从输入目录选择 input_refs。" if inputs else "本轮没有会话文件目录，禁止填 input_refs。")
            + ("" if ctx.coordination_version == 1 else "本轮不可使用 @current_request。")
            + (f"\n上次校验未通过，请修正后完整重交。{ctx.intake_retry}" if ctx.intake_retry else "")
            + "\n【用户原文】以下是 task 和 context 的唯一摘录来源，须逐字连续。context 仅补充 task 外必要的用户条件，通常省略。\n"
            + ctx.original_goal)])


async def accept_route(ctx):
    route_error = ""
    decision = None
    if (ctx.intake and isinstance(ctx.message, AIMessage) and not ctx.message.invalid_tool_calls and len(ctx.message.tool_calls) == 1
            and ctx.message.tool_calls[0]["name"] == ctx.route_tool.name):
        try:
            decision = IntakeRouteDecision.model_validate(ctx.message.tool_calls[0]["args"])
            if decision.clarification_field and (decision.mode != "clarify" or not ctx.project_intake):
                raise ValueError("Only a project clarification can request a plan title")
            if decision.mode == "document_help":
                if (decision.answer or decision.question or decision.goals or not any(
                        isinstance(m, AIMessage) and DOCUMENT_BLOCK.search(m.text) for m in ctx.request.messages[:ctx.user_index])):
                    raise ValueError("Document navigation requires an existing document and no additional task")
                return ModelResponse(result=[AIMessage(content="请在对应回答末尾点击“查看正文”打开文稿。",
                    additional_kwargs={"ndt_ui_help": True})])
            if decision.mode == "clarify":
                if not ctx.clarification_allowed or decision.goals or decision.answer or not decision.question:
                    raise ValueError("澄清只允许提交一个必要问题。")
                ctx.clarification = decision.question
                return None
            if not decision.goals or decision.question or decision.mode == "delegate" and decision.answer:
                raise ValueError("委派或直答需明确目标，委派不能同时提交答复。")
            if (ctx.project_intake or ctx.coordination_version == 1) and any(r.role == "outcome" and (not r.output or not r.operation) for r in decision.goals):
                raise ValueError("Each project goal must declare its expected output and operation")
            assessed = assess_request(ctx.original_goal, decision.goals, supplements=ctx.active_inputs[1:],
                                      clarification_prompts=ctx.clarification_prompts, honor_registered_scope=ctx.project_intake,
                                      coordination_version=ctx.coordination_version)
            if any(goal.constraints.get("formal_document") and (
                    len(assessed) != 1 or not goal.direct or goal.output != "answer" or goal.operation != "compose")
                    for goal in assessed):
                raise ValueError("Formal text requires one self-contained composition")
            selected = await bind_registered_specimens(ctx, assessed)
            if ctx.coordination_version == 1 and not ctx.control.store.project_id:
                selected = tuple(replace(goal, need="unavailable",
                    reason="当前会话没有可读取的项目。请在具备访问权限的项目中继续，或提供获准读取的资料。")
                    if goal.need == "project" and goal.operation != "execute_plan" else goal for goal in selected)
            if decision.mode == "direct_answer":
                check_direct_answer(ctx, selected, decision.answer)
            adopted_at_intake = None
            if (ctx.control is not None and ctx.task_contract is not None and ctx.task_contract["state"] == "pending_intake"
                    and ctx.plan_store is not None and len(selected) == 1):
                from app.ndt.delivery_goals import _PLAN_ID
                from app.ndt.task_contract import bind_plan_adoption
                explicit_ids = {item.lower() for item in _PLAN_ID.findall(selected[0].text)}
                candidate_id = next(iter(explicit_ids)) if len(explicit_ids) == 1 else None
                if not explicit_ids and takeover_reference(selected, "0" * 32)[0]:
                    recent, _ = await ctx.plan_store.list(limit=1, offset=0)
                    candidate_id = recent[0].plan_id if recent else None
                if candidate_id and (selection := takeover_reference(selected, candidate_id)[1]):
                    try:
                        candidate = await ctx.plan_store.read(candidate_id)
                    except (PlanNotFoundError, PlanConflictError, PermissionError) as exc:
                        raise ValueError("无法核对当前请求指明的计划，请确认原计划范围。") from exc
                    adopted_goal = await bind_plan_adoption(ctx.control, ctx.plan_store, candidate, selected[0], selection=selection)
                    selected = (adopted_goal,)
                    adopted_at_intake = candidate, selection
            if ctx.control is not None and ctx.task_contract is not None:
                await ctx.control.bind_task_goals(selected)
                ctx.task_contract = ctx.control.task_contract
            ctx.goals = selected
            if decision.mode == "direct_answer":
                if not decision.answer:
                    ctx.next_stage = "direct_answer"
                    ctx.progress = {"turn": ctx.user_turn_id}
                    return None
                ctx.direct = (selected[0], decision.answer)
                return None
            possible = any(g.need != "unavailable" and (not g.web or ctx.web_search_enabled) for g in selected)
            if not possible or not ctx.action_available:
                rows = [{"goal_id": g.id, "task": g.text, "answer": g.gap if g.need == "unavailable" else
                         WEB_SEARCH_DISABLED_NOTICE if g.web and not ctx.web_search_enabled else "本轮委派不可用，当前任务尚未执行。",
                         "status": "gap", "web": g.web, "source_call_ids": []} for g in selected]
                return ModelResponse(result=[AIMessage(content="\n\n".join(dict.fromkeys(r["answer"] for r in rows)),
                    usage_metadata=ctx.message.usage_metadata, additional_kwargs={"ndt_delivery": {
                        "kind": "general", "goals": rows, "source_call_ids": [], "engineering_approval": False},
                         **({"delegation_delivery_gated": True, "ndt_delivery_failed": True} if possible else {}),
                         **({"web_search_disabled": True} if all(g.web for g in selected) and not ctx.web_search_enabled else {})})])
            mark = {"turn": ctx.user_turn_id}
            if any(g.registered_specimen_scope for g in selected):
                mark["registered_specimen_rows"] = {g.id: list(g.required_rows) for g in selected if g.registered_specimen_scope}
            ctx.progress = mark
            ctx.dispatch_decision = decision
            ctx.adoption = adopted_at_intake
            return None
        except ValidationError as exc:
            details = "；".join(f"{'.'.join(map(str, item['loc']))} ({item['type']})"
                               for item in exc.errors(include_url=False, include_context=False, include_input=False)[:4])
            route_error = f"修正下列路由字段：{details}。"
            misplaced = ctx.message.tool_calls[0]["args"].get("context")
            if ctx.coordination_version == 1 and isinstance(misplaced, list):
                # Do not guess which workers own a misplaced top-level input.
                excerpts = [text[:160] for text in misplaced[:4] if isinstance(text, str) and text.strip() and text in ctx.original_goal]
                if excerpts:
                    route_error += ("顶层 context 中的用户原文须移入所属 outcome 的 context，不得删掉。"
                                    + json.dumps(excerpts, ensure_ascii=False))
        except ValueError as exc:
            route_error = (exc.args[0] if type(exc) is ValueError and exc.args and isinstance(exc.args[0], str)
                           else "Use the required route fields and value types.")
        if route_error and ctx.control is not None and ctx.task_contract is not None:
            with ctx.control.state_lock:
                ctx.control.state.setdefault("coordination_audit", []).append({"kind": "route_rejected",
                    "call_id": ctx.message.tool_calls[0].get("id"), "reason": route_error})
            await ctx.control.persist()
    if not any(c["name"] == ctx.route_tool.name for c in ctx.message.tool_calls):
        return ModelResponse(result=[AIMessage(content="未通过本轮路由核验。", usage_metadata=ctx.message.usage_metadata, additional_kwargs={
            "ndt_delivery_failed": True, "delegation_delivery_gated": True})])
    return ctx.retry("intake", ctx.message, route_error or "请调用 route_request，仅提交一次结构化路由。")


def allowed_text(answer):
    return 0 < len(answer) <= 4000 and bool(answer.strip()) and ":::ndt-" not in answer


def check_direct_answer(ctx, goals, answer=None):
    contract = ctx.task_contract or {}
    if (len(goals) != 1 or ctx.plan_input_reply or ctx.delegated_calls or ctx.tool_history
            or ctx.preview_source or getattr(ctx.operations, "preview_only", False)
            or contract.get("inputs") or contract.get("input_gaps") or getattr(ctx.operations, "conversation_inputs", None)
            or ctx.mode in {"plan", "analysis", "report"} or ctx.active_inputs[1:]
            or answer and not allowed_text(answer)):
        raise ValueError("该请求需要委派或核验证据。")
    goal = goals[0]
    if (not goal.direct or goal.output != "answer" or goal.operation not in {"read", "compose", "compute"}
            or goal.constraints or goal.input_refs or goal.depends_on or goal.delivery_target or goal.execution_methods or goal.delivery_requirements
            or goal.source_context or goal.required_rows or goal.registered_specimen_scope or goal.work_order):
        raise ValueError("直答只适用于单个纯问答目标。")


def clarification(ctx):
    call = {"name": "ask_clarification", "args": {"question": ctx.clarification, "clarification_type": "missing_info"},
            "id": ctx.message.tool_calls[0]["id"]}
    message = clone_ai_message_with_tool_calls(ctx.message, [call], content="")
    if ctx.message.tool_calls[0]["args"].get("clarification_field") == "plan_title":
        message.additional_kwargs["ndt_plan_title_request"] = call["id"]
    return ModelResponse(result=[message])
