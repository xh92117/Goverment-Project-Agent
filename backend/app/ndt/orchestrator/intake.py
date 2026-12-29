import json
import re
from dataclasses import replace
from functools import partial

from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.runtime import Runtime
from pydantic import ValidationError

from app.ndt.delivery_goals import (
    SUPPLIED,
    USER_SUPPLEMENT,
    UserGoal,
    assess_request,
    clarification_owners,
    clause_goals,
    declared_goal_count,
    explicit_official_catalog_lookup,
    formal_draft_request,
    leading_greeting,
    local_sources_only,
    resolve_registered_project_specimens,
    standard_candidate_group,
    takeover_reference,
)
from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.retrieval import normalize_number
from app.ndt.message_inspect import extract_turn_tool_calls
from app.ndt.model_call import locked_tool, select_tools
from app.ndt.orchestrator.documents import _DOCUMENT_CLAIM, _DRAFT_OPERATIONS, _SAVED_DOCUMENT, _SENT_DRAFT, _document_goal_kind
from app.ndt.orchestrator.history import recover_turn, restore_goals
from app.ndt.orchestrator.inputs import (
    _ASK_FIRST,
    _DOCUMENT_HELP,
    _ENGINEERING_CONTENT,
    _EXPLICIT_LOOKUP,
    _NO_ASK,
    _NO_STANDARD_LOOKUP,
    _NUMBER_DASHES,
    _PROJECT_ACKNOWLEDGEMENT,
    _REPORT_PUBLICATION_NEEDED,
    _STANDARD_LOOKUP,
    _STANDARD_NUMBER,
    _STANDARD_TOPIC,
    _clarified_plan_lookup,
    _resume_after_clarification,
)
from app.ndt.orchestrator.plans import _PLAN_REVIEW_PENDING, _plan_clarification_reply
from app.ndt.orchestrator.protocols import FinalDeliveryVerdict
from app.ndt.orchestrator.state import TurnContext
from app.ndt.planning import PlanConflictError, PlanNotFoundError
from app.ndt.schemas import project_registered_inputs
from app.ndt.tools import NdtTools
from app.ndt.web_access import WEB_SEARCH_DISABLED_NOTICE, active_input_fields
from deerflow.agents.middlewares.tool_call_metadata import clone_ai_message_with_tool_calls


async def bind_registered_specimens(ctx, goals, pinned=None):
    if not any(g.registered_specimen_scope for g in goals):
        return goals
    rows = None
    if isinstance(ctx.lead.operations, NdtTools):
        project = await ctx.lead.operations.authorize()
        rows = project_registered_inputs(project.metadata)["specimen_ids"]["values"]
    return resolve_registered_project_specimens(goals, rows, previously_bound=pinned)


def dispatch_scope(ctx, goals):
    return canonical_json_hash([ctx.user_turn_id, [(g.id, g.text) for g in goals]])


async def read_turn(ctx):
    ctx.user_index = next(
        (index for index in range(len(ctx.request.messages) - 1, -1, -1)
         if isinstance(ctx.request.messages[index], HumanMessage) and not ctx.request.messages[index].name),
        None,
    )
    if ctx.user_index is None:
        return await ctx.invoke(ctx.request)
    ctx.control = ctx.lead.approval_middleware.control if ctx.lead.approval_middleware is not None else None
    ctx.task_contract = ctx.control.task_contract if ctx.control is not None else None
    ctx.coordination_version = ctx.task_contract["version"] if ctx.task_contract is not None else None
    fields = active_input_fields(ctx.request.messages[:ctx.user_index + 1])
    ctx.active_inputs = tuple(value for _, value in fields)
    ctx.clarification_prompts = tuple(prompt for prompt, _ in fields[1:])
    ctx.original_goal = _resume_after_clarification(ctx.active_inputs[0], ctx.clarification_prompts) if ctx.clarification_prompts else ctx.active_inputs[0]
    ctx.user_text = USER_SUPPLEMENT.join(ctx.active_inputs)
    ctx.latest_text = ctx.request.messages[ctx.user_index].text
    ctx.plan_input_reply = _plan_clarification_reply(ctx.request.messages, ctx.user_index)
    if (not ctx.plan_input_reply and ctx.clarification_prompts and ctx.lead.project_intake and isinstance(ctx.lead.operations, NdtTools)
            and not ctx.lead.operations.preview_only):
        if lookup := _clarified_plan_lookup(ctx.original_goal, fields):
            task, title = lookup
            heads = await ctx.lead.operations.datasets.projects.list_deliverable_heads(ctx.lead.operations.project_id)
            if not any(row.deliverable_type == "plan" and row.title == title for row in heads):
                answer = f"当前项目未找到标题为「{title}」的已保存检测方案，因此没有可核对的方案版本。"
                return ModelResponse(result=[AIMessage(content=answer, additional_kwargs={"ndt_delivery": {
                    "kind": "professional", "goals": [{"goal_id": "g1", "task": task, "answer": answer, "status": "gap",
                                                       "web": False, "source_call_ids": []}],
                    "source_call_ids": [], "engineering_approval": False}})])
    if ctx.lead.project_intake and fields == (("", ctx.latest_text),) and _PROJECT_ACKNOWLEDGEMENT.fullmatch(ctx.latest_text):
        # A bare acknowledgement neither identifies a new deliverable nor approves a tool.
        # Respect structured clarification and the existing web continuation above.
        history = ctx.request.messages[:ctx.user_index]
        previous = next((i for i in range(len(history) - 1, -1, -1)
                         if isinstance(history[i], HumanMessage) and not history[i].name
                         and not _PROJECT_ACKNOWLEDGEMENT.fullmatch(history[i].text)), None)
        if previous is not None:
            prior_turn = []
            for prior in history[previous + 1:]:
                if isinstance(prior, HumanMessage) and not prior.name:
                    break
                prior_turn.append(prior)
            final = next((m for m in reversed(prior_turn) if isinstance(m, AIMessage) and m.text.strip()), None)
            if final and (
                final.additional_kwargs.get("ndt_delivery_failed") or final.text == _REPORT_PUBLICATION_NEEDED
            ) and any(g.get("output") == "report" for g in
                      (recover_turn(ctx.request.state, prior_turn, history[previous].id).get("ndt_progress") or {}).get("goals", [])):
                return ModelResponse(result=[AIMessage(content=
                    "如果要接着生成这份报告，请先确认要引用的分析结果是否已发布到当前项目，再发送具体请求。"
                    "如「根据刚发布的结果生成报告草稿」。")])
        return ModelResponse(result=[AIMessage(content=
            "请告诉我接下来要完成的具体请求，例如继续解读结果、起草报告或核对标准。")])

    # UI navigation is not a new engineering conclusion. Keep this response
    # server-authored and narrowly matched; arbitrary professional text still
    # needs the exact current-turn receipts below.
    if _DOCUMENT_HELP.fullmatch(ctx.user_text):
        available = any(isinstance(m, AIMessage) and not m.tool_calls
            and re.search(r'^:::ndt-document\{kind="(?:plan|report)"(?: preview="[a-f0-9]{32,64}")?\}', m.text, re.M)
            for m in ctx.request.messages[:ctx.user_index])
        return ModelResponse(result=[AIMessage(content=(
            "在上一条包含正文的回答末尾点击「查看正文」，即可预览或编辑。对话草稿不等于已保存成果；需要保存时在正文窗口操作。"
            if available else "在包含正文的回答末尾点击「查看正文」。当前会话未找到可打开的正文；仅有生成说明不等于已经生成草稿。"),
            additional_kwargs={"ndt_ui_help": True})])
    draft_match = formal_draft_request(ctx.user_text)
    ctx.formal_draft = bool(draft_match)
    ctx.document_kind = draft_match["kind"] if draft_match else None
    ctx.ask_first = bool(_ASK_FIRST.search(_NO_ASK.sub("", ctx.latest_text)))
    ctx.no_questions = (bool(_NO_ASK.search(ctx.latest_text)) and not ctx.ask_first
                    or bool(ctx.plan_input_reply and _NO_ASK.search(ctx.original_goal)))
    ctx.turn = ctx.request.messages[ctx.user_index + 1:]
    ctx.user_turn_id = ctx.request.messages[ctx.user_index].id
    ctx.resume(recover_turn(ctx.request.state, ctx.turn, ctx.user_turn_id))
    ctx.delegated_calls = {
        c["id"]: c for c in extract_turn_tool_calls(ctx.turn)
        if c.get("name") == "ndt_action" and isinstance(c.get("id"), str)
        and isinstance(c.get("args"), dict) and isinstance(c["args"].get("action"), dict)
        and c["args"]["action"].get("operation") in _DRAFT_OPERATIONS
    }
    ctx.tool_history = any(isinstance(m, ToolMessage) for m in ctx.turn)
    ctx.pending = next((m.additional_kwargs.get(_PLAN_REVIEW_PENDING) for m in reversed(ctx.request.messages[:ctx.user_index])
                    if isinstance(m, AIMessage) and not m.tool_calls and m.text), None)
    ctx.pending_goal = UserGoal("g1", ctx.original_goal)
    ctx.explicit_pending = (isinstance(ctx.pending, str) and re.fullmatch(r"[a-f0-9]{32}", ctx.pending)
                        and takeover_reference((ctx.pending_goal,), ctx.pending) == (ctx.pending_goal.id, "id"))
    restored = await restore_goals(
        contract=ctx.task_contract, checkpoint=ctx.checkpoint, user_turn_id=ctx.user_turn_id, turn=ctx.turn,
        original_goal=ctx.original_goal, active_inputs=ctx.active_inputs, clarification_prompts=ctx.clarification_prompts,
        bind_registered_specimens=partial(bind_registered_specimens, ctx), dispatch_scope=partial(dispatch_scope, ctx),
        delegated_calls=ctx.delegated_calls, project_intake=ctx.lead.project_intake,
        tool_history=ctx.tool_history, pending_plan=bool(ctx.plan_input_reply or ctx.explicit_pending),
    )
    ctx.goals, ctx.progress = restored.goals, restored.progress
    if restored.unavailable:
        rows = [{"goal_id": g.id, "task": g.text, "answer": g.gap, "status": "gap", "web": g.web,
                 "source_call_ids": []} for g in ctx.goals]
        return ModelResponse(result=[AIMessage(content="\n\n".join(dict.fromkeys(row["answer"] for row in rows)),
            additional_kwargs={"ndt_delivery": {"kind": "professional", "goals": rows, "source_call_ids": [],
                                                "engineering_approval": False}})])
    ctx.scope_key = dispatch_scope(ctx, ctx.goals)


async def resolve_scope(ctx):
    ctx.supplement_owners = clarification_owners(ctx.goals, ctx.original_goal, ctx.clarification_prompts)
    bindings = {c["id"]: binding for c in extract_turn_tool_calls(ctx.turn)
                if (binding := ctx.dispatches.get(c["id"])) and binding["scope"] == ctx.scope_key}
    ctx.bound_calls = set(bindings)
    ctx.composition_marks = {key: item["composition"] for key, item in bindings.items() if item["composition"]}
    ctx.valid_compositions = {}
    ctx.standard_web_calls = {key: item["standard_web_goal"] for key, item in bindings.items()
                              if key in ctx.delegated_calls and item["standard_web_goal"]}
    ctx.standard_web_goals = set(ctx.standard_web_calls.values())
    ctx.lookup_history = [item["lookup"] for item in bindings.values() if isinstance(item["lookup"], dict)]
    ctx.takeovers = {key: item["takeover"] for key, item in bindings.items() if item["takeover"]}
    ctx.current_fact = all(goal.web for goal in ctx.goals)
    ctx.mixed_web = not ctx.current_fact and any(goal.web for goal in ctx.goals)
    ctx.direct_request = all(goal.direct for goal in ctx.goals)
    ctx.local_text = "\n".join(g.text for g in ctx.goals if not g.web) if ctx.mixed_web else ctx.user_text
    ctx.targets = clause_goals(ctx.user_text)
    ctx.standard_numbers = {target.standard for target in ctx.targets if target.standard} or {
        normalize_number(code.translate(_NUMBER_DASHES)) for code in _STANDARD_NUMBER.findall(ctx.user_text) if any(c.isdigit() for c in code)}
    standard_request = _NO_STANDARD_LOOKUP.sub("", ctx.user_text)
    ctx.standard = any(g.need == "standard" for g in ctx.goals) or bool(
        (ctx.targets or ctx.standard_numbers or _STANDARD_TOPIC.search(standard_request))
        and _STANDARD_LOOKUP.search(standard_request) and not SUPPLIED.search(ctx.local_text))
    ctx.local_only = local_sources_only(ctx.user_text)
    ctx.explicit_lookup = bool(not ctx.direct_request and _EXPLICIT_LOOKUP.search(ctx.local_text.removeprefix(leading_greeting(ctx.local_text))) or ctx.current_fact or ctx.standard
                           or (ctx.mixed_web and ctx.lead.web_search_enabled)) and not ctx.formal_draft
    ctx.candidate_group = standard_candidate_group(ctx.goals) if isinstance(ctx.lead.operations, NdtTools) and not ctx.lead.operations.preview_only else None
    ctx.goal_clauses = {
        g.id: ctx.targets if len(ctx.goals) == 1 else clause_goals(USER_SUPPLEMENT.join(
            [g.text, *g.worker_context, *(value for value, owners in zip(ctx.active_inputs[1:], ctx.supplement_owners) if g.id in owners)]))
        for g in ctx.goals if ctx.standard or _document_goal_kind(g)
    }
    if ctx.candidate_group:
        ctx.goal_clauses[ctx.candidate_group.clause_id] = (ctx.candidate_group.clause,)
    ctx.check_clause_sources = ctx.standard or any(ctx.goal_clauses.values())
    ctx.multiple_goals = len(ctx.goals) > 1 or not ctx.progress and declared_goal_count(ctx.original_goal, include_references=True) > 1
    ctx.intake = (not ctx.delegated_calls and not ctx.progress and not ctx.ask_first and ctx.request.tool_choice != "research_review"
               and not ctx.tool_history and (not ctx.lead.legacy or ctx.lead.project_intake or ctx.multiple_goals or explicit_official_catalog_lookup(ctx.original_goal) or not (
                  ctx.formal_draft or ctx.standard or ctx.lead.mode in {"qa", "plan", "analysis", "report"} and _ENGINEERING_CONTENT.search(ctx.user_text))))
    if ctx.task_contract is not None and ctx.task_contract["state"] == "pending_intake" and not ctx.ask_first and not ctx.plan_input_reply:
        ctx.intake = ctx.request.tool_choice != "research_review"
    ctx.intake_retry = ctx.feedback.get("intake", False)
    ctx.review_retry = ctx.feedback.get("review")
    ctx.prior_review = FinalDeliveryVerdict.model_validate(ctx.review_retry["accepted"]) if isinstance(ctx.review_retry, dict) and "accepted" in ctx.review_retry else None
    if ctx.lookup_history and ctx.prior_review is None and ctx.lookup_history[-1].get("completed"):
        ctx.prior_review = FinalDeliveryVerdict(kind="professional", goal_results=ctx.lookup_history[-1]["completed"])
    ctx.carried_ids = {row.goal_id for row in ctx.prior_review.goal_results} if ctx.prior_review else set()
    ctx.dispatch_feedback = ctx.feedback.get("dispatch") if isinstance(ctx.feedback.get("dispatch"), str) else None
    if ctx.dispatch_feedback:
        ctx.request = ctx.request.override(messages=[*ctx.request.messages, HumanMessage(name="dispatch_feedback", content=ctx.dispatch_feedback)])
        ctx.intake = ctx.intake or not ctx.progress and not ctx.delegated_calls
    ctx.intake = ctx.intake and not locked_tool(ctx.request)


async def prepare_intake(ctx):
    if ctx.lead.legacy:
        ctx.request = ctx.lead.intake_request(ctx.request, ctx.lead.project_intake)
        return
    ctx.request = select_tools(ctx.request, tools=[ctx.lead.route_tool], tool_choice=ctx.lead.route_tool.name,
        messages=[*ctx.request.messages, HumanMessage(name="goal_intake", content=
            "先选择 mode。无需项目、查证、专业判断、额外材料或外部操作的单一普通问答，可用 direct_answer，填写一个 self_contained 的 answer 目标和答复。"
            "仅在必要信息缺失时用 clarify 并只填 question。其他请求用 delegate，只填 goals。"
            "按期望的独立结果定义 outcome，填写 outcome_basis、need、output、operation。task 逐字摘录连续用户原文；数据、条件、背景放在对应目标的 context，不额外列为目标。"
            "来源、引文、输出要求和查法用 source_requirement、citation_requirement、output_requirement、execution_method，只填 role、task、for_goals。"
            "for_goals、depends_on 引用 goals 中从 1 开始的位置。完整覆盖原文，保留独立分工与依赖。指定资料使用已授权 input_refs，写入仅限用户明确要求，预览用 preview。"
            + ("单个自足或附件回答可用 task=@current_request 表示整条请求。" if ctx.coordination_version == 1 else "")
            + "\n用户原始请求：\n" + ctx.original_goal
            + (f"\n上次校验未通过，请修正后完整重交。{ctx.intake_retry}" if ctx.intake_retry else ""))])


async def prepare_clarification(ctx):
    ctx.request = select_tools(ctx.request, tools=[t for t in ctx.request.tools if t.name == "ask_clarification"],
        tool_choice="ask_clarification", messages=[*ctx.request.messages, HumanMessage(name="clarification_route",
            content="用户要求先提问。本轮只询问完成原任务所缺的必要信息，等待用户回复。")])


async def accept_route(ctx):
    route_error = ""
    decision = None
    if (ctx.intake and isinstance(ctx.message, AIMessage) and not ctx.message.invalid_tool_calls and len(ctx.message.tool_calls) == 1
            and ctx.message.tool_calls[0]["name"] == ctx.lead.route_tool.name):
        try:
            decision = ctx.lead.decode_route(ctx.message.tool_calls[0]["args"])
            if decision.mode == "clarify":
                if not ctx.clarification_allowed or decision.goals or decision.answer or not decision.question:
                    raise ValueError("澄清只允许提交一个必要问题。")
                ctx.clarification = decision.question
                return None
            if not decision.goals or decision.question or decision.mode == "delegate" and decision.answer:
                raise ValueError("委派或直答需明确目标，委派不能同时提交答复。")
            if (ctx.lead.project_intake or ctx.coordination_version == 1) and any(r.role == "outcome" and (not r.output or not r.operation) for r in decision.goals):
                raise ValueError("Each project goal must declare its expected output and operation")
            assessed = assess_request(ctx.original_goal, decision.goals, supplements=ctx.active_inputs[1:],
                                      clarification_prompts=ctx.clarification_prompts, honor_registered_scope=ctx.lead.project_intake,
                                      coordination_version=ctx.coordination_version)
            selected = await bind_registered_specimens(ctx, assessed)
            if ctx.coordination_version == 1 and not ctx.control.store.project_id:
                selected = tuple(replace(goal, need="unavailable",
                    reason="当前会话没有可读取的项目。请在具备访问权限的项目中继续，或提供获准读取的资料。")
                    if goal.need == "project" and goal.operation != "execute_plan" else goal for goal in selected)
            if decision.mode == "direct_answer":
                check_direct_answer(ctx, selected, decision.answer)
            adopted_at_intake = None
            if (ctx.control is not None and ctx.task_contract is not None and ctx.task_contract["state"] == "pending_intake"
                    and ctx.lead.plan_store is not None and len(selected) == 1):
                from app.ndt.delivery_goals import _PLAN_ID
                from app.ndt.task_contract import bind_plan_adoption
                explicit_ids = {item.lower() for item in _PLAN_ID.findall(selected[0].text)}
                candidate_id = next(iter(explicit_ids)) if len(explicit_ids) == 1 else None
                if not explicit_ids and takeover_reference(selected, "0" * 32)[0]:
                    recent, _ = await ctx.lead.plan_store.list(limit=1, offset=0)
                    candidate_id = recent[0].plan_id if recent else None
                if candidate_id and (selection := takeover_reference(selected, candidate_id)[1]):
                    try:
                        candidate = await ctx.lead.plan_store.read(candidate_id)
                    except (PlanNotFoundError, PlanConflictError, PermissionError) as exc:
                        raise ValueError("无法核对当前请求指明的计划，请确认原计划范围。") from exc
                    adopted_goal = await bind_plan_adoption(ctx.control, ctx.lead.plan_store, candidate, selected[0], selection=selection)
                    selected = (adopted_goal,)
                    adopted_at_intake = candidate, selection
            if ctx.control is not None and ctx.task_contract is not None:
                await ctx.control.bind_task_goals(selected)
                ctx.task_contract = ctx.control.task_contract
            ctx.goals = selected
            if decision.mode == "direct_answer":
                ctx.direct = (selected[0], decision.answer)
                return None
            possible = any(g.need != "unavailable" and (not g.web or ctx.lead.web_search_enabled) for g in selected)
            if not possible or not ctx.action_available:
                rows = [{"goal_id": g.id, "task": g.text, "answer": g.gap if g.need == "unavailable" else
                         WEB_SEARCH_DISABLED_NOTICE if g.web and not ctx.lead.web_search_enabled else "本轮委派不可用，当前任务尚未执行。",
                         "status": "gap", "web": g.web, "source_call_ids": []} for g in selected]
                return ModelResponse(result=[AIMessage(content="\n\n".join(dict.fromkeys(r["answer"] for r in rows)),
                    usage_metadata=ctx.message.usage_metadata, additional_kwargs={"ndt_delivery": {
                        "kind": "general", "goals": rows, "source_call_ids": [], "engineering_approval": False},
                         **({"delegation_delivery_gated": True, "ndt_delivery_failed": True} if possible else {}),
                         **({"web_search_disabled": True} if all(g.web for g in selected) and not ctx.lead.web_search_enabled else {})})])
            mark = {"turn": ctx.request.messages[ctx.user_index].id,
                    "goals": [{"id": g.id, "text": g.text, "need": g.need, "reason": g.reason,
                               **({"outcome_basis": g.outcome_basis} if g.outcome_basis else {}),
                               **({"input_refs": list(g.input_refs)} if g.input_refs else {}),
                               **({"delivery_target": g.delivery_target} if g.delivery_target else {}),
                               **({"clarification_inputs": list(g.clarification_inputs)} if g.clarification_inputs else {}),
                               **({"source_context": g.source_context} if g.source_context else {}),
                               **({"output": g.output, "operation": g.operation} if g.output or g.operation else {}),
                               **({"required_rows": list(original.required_rows)} if original.required_rows else {}),
                               **({"context": list(g.context)} if g.context else {}),
                               **({"delivery_requirements": [{"kind": kind, "text": text} for kind, text in g.delivery_requirements]}
                                  if g.delivery_requirements else {}),
                               **({"execution_methods": list(g.execution_methods)} if g.execution_methods else {}),
                               **({"work_order": g.work_order} if g.work_order else {}),
                               **({"depends_on": [int(key[1:]) for key in g.depends_on]} if g.depends_on else {})}
                              for original, g in zip(assessed, selected, strict=True)]}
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
    if ctx.intake and (ctx.coordination_version == 1 or not ctx.corrected or ctx.multiple_goals or ctx.lead.project_intake) and isinstance(ctx.message, AIMessage) and (
            not ctx.lead.legacy or any(c["name"] == ctx.lead.route_tool.name for c in ctx.message.tool_calls)
            or ctx.lead.project_intake and not any(c["name"] == "ask_clarification" for c in ctx.message.tool_calls)
            or (ctx.multiple_goals or ctx.lead.project_intake) and any(c["name"] == "ndt_action" for c in ctx.message.tool_calls)):
        # An unclassified answer cannot stand in for this turn's source assessment.
        if not ctx.intake_retry and (ctx.lead.legacy or any(c["name"] == ctx.lead.route_tool.name for c in ctx.message.tool_calls)):
            if route_error and decision is not None and ctx.coordination_version == 1:
                # The failed tool call is suppressed. Return only bounded, user-authored
                # excerpts and their ownership, never free-form model explanations.
                previous = []
                for index, route in enumerate(decision.goals, 1):
                    entry = {"position": index, "role": route.role,
                             "task": route.task[:120] if route.task in ctx.original_goal else None}
                    if route.role == "outcome":
                        entry["depends_on"] = route.depends_on
                        entry["work_order"] = route.work_order
                        entry["context"] = [part[:120] for part in route.context[:4] if part in ctx.original_goal]
                    else:
                        entry["for_goals"] = route.for_goals
                    previous.append(entry)
                route_error += ("\n上次未通过的分工草稿（仅供定位，task 只显示原文开头，空值表示未找到连续原文）。"
                                "保留正确岗位和依赖。范围、条件或已知事实保留为相关岗位的 context，不另建岗位。调整顺序后重算位置引用。\n"
                                + json.dumps(previous, ensure_ascii=False))
            return ctx.retry("intake", ctx.message, route_error or True)
        return ModelResponse(result=[AIMessage(content="未能把本轮所需能力与原请求对应起来，当前答复未通过核验。",
            usage_metadata=ctx.message.usage_metadata,
            additional_kwargs={"delegation_delivery_gated": True, "ndt_delivery_failed": True})])


def check_direct_answer(ctx, goals, answer):
    if (len(goals) != 1 or not answer.strip() or ctx.multiple_goals or ctx.formal_draft or ctx.standard
            or any(term in ctx.user_text or term in answer for term in (
                "项目", "写入", "保存", "发布", "提交", "发送", "上传", "附件", "读取", "联网", "文件",
                "检测", "验收", "标准", "规范", "条款", "鉴定", "审批", "超声", "磁粉", "射线", "渗透"))
            or ctx.explicit_lookup or ctx.targets or ctx.plan_input_reply or ctx.delegated_calls or ctx.tool_history
            or ctx.lead.preview_source or getattr(ctx.lead.operations, "preview_only", False)
            or ctx.lead.mode in {"plan", "analysis", "report"} or ctx.active_inputs[1:]
            or _ENGINEERING_CONTENT.search(ctx.user_text) or _ENGINEERING_CONTENT.search(answer)
            or _DOCUMENT_CLAIM.search(answer) or _SAVED_DOCUMENT.search(answer) or _SENT_DRAFT.search(answer)
            or ":::ndt-" in answer):
        raise ValueError("该请求需要委派或核验证据。")
    goal = goals[0]
    if (not goal.direct or goal.output != "answer" or goal.operation not in {"read", "compose", "compute"}
            or goal.input_refs or goal.depends_on or goal.delivery_target or goal.execution_methods or goal.delivery_requirements
            or goal.source_context or goal.registered_specimen_scope or goal.work_order):
        raise ValueError("直答只适用于单个纯问答目标。")

async def intake_node(state, runtime: Runtime[TurnContext]):
    await prepare_intake(runtime.context)
    return {"ndt_stage": "intake"}


async def clarify_node(state, runtime: Runtime[TurnContext]):
    ctx = runtime.context
    if ctx.clarification:
        call = {"name": "ask_clarification", "args": {"question": ctx.clarification, "clarification_type": "missing_info"},
                "id": ctx.message.tool_calls[0]["id"]}
        ctx.reply = ModelResponse(result=[clone_ai_message_with_tool_calls(ctx.message, [call], content="")])
    else:
        await prepare_clarification(ctx)
    return {"ndt_stage": "clarify"}
