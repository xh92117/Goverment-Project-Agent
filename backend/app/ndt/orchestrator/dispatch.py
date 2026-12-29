import json
from dataclasses import replace
from uuid import uuid4

from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.runtime import Runtime

from app.ndt.delivery_goals import (
    GoalResult,
    bind_dispatch,
    clarification_owners,
    independent_answer_plan,
    local_answer_component,
    local_sources_only,
    public_clause_reads,
    shared_catalog_context,
    shared_private_document,
    standard_candidate_group,
    takeover_reference,
    worker_scope,
)
from app.ndt.integrations import WEB_TOOL_NAMES
from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.access_sop import STANDARD_SEARCH_OPERATIONS
from app.ndt.model_call import select_tools
from app.ndt.orchestrator.documents import _DRAFT_OPERATIONS
from app.ndt.orchestrator.inputs import _NO_PUBLISH
from app.ndt.orchestrator.intake import dispatch_scope
from app.ndt.orchestrator.outcomes import accepted_research, finish_goals, goal_records, reviewed_reply
from app.ndt.orchestrator.plans import _PLAN_CLARIFICATION, _bind_plan_resume_inputs, _pending_plan_inputs
from app.ndt.orchestrator.protocols import FinalDeliveryVerdict
from app.ndt.orchestrator.retries import fail_final_response, retry_coordination
from app.ndt.orchestrator.state import TurnContext
from app.ndt.planning import PlanConflictError, PlanNotFoundError, bind_plan_reply
from app.ndt.research import shared_catalog_tools
from app.ndt.tools import NdtTools
from app.ndt.web_access import WEB_SEARCH_DISABLED_NOTICE
from deerflow.agents.middlewares.tool_call_metadata import clone_ai_message_with_tool_calls


async def resume_bound_plan(ctx):
    if ctx.plan_input_reply and not ctx.delegated_calls and ctx.lead.plan_store is not None and ctx.lead.delegation_enabled and any(
        getattr(tool, "name", None) == "ndt_action" for tool in ctx.request.tools
    ):
        mark, answer = ctx.plan_input_reply
        if answer is None:
            return ModelResponse(result=[AIMessage(content="补充内容未通过字段校验，请重新提供该项信息。")])
        try:
            saved = await ctx.lead.plan_store.read(mark["plan_id"])
            if mark.get("coordination_version") == 1:
                answers = bind_plan_reply(saved, mark, **answer)
            elif saved.coordination_contract is not None:
                raise PlanConflictError("A coordinated plan requires a reviewed shared question")
            elif saved.revision != mark["revision"] or not any(
                row.get("node_id") == answer.node_id and any(item.field == answer.field for item in _pending_plan_inputs(row))
                for row in saved.results
            ):
                raise PlanConflictError("The requested input is no longer pending at this revision")
            else:
                answers = [answer]
            if ctx.task_contract is not None:
                from app.ndt.task_contract import bind_plan_adoption
                adopted_goal = ctx.goals[0]
                if len(ctx.goals) != 1:
                    raise PlanConflictError("A plan reply must own one current whole-plan goal")
                if ctx.task_contract["state"] == "pending_intake":
                    adopted_goal = replace(adopted_goal, output="answer", operation="execute_plan", outcome_basis=ctx.original_goal)
                adopted_goal = await bind_plan_adoption(ctx.control, ctx.lead.plan_store, saved, adopted_goal, selection="question",
                    question_binding=mark, reply_proof=answer if isinstance(answer, dict) else answer.model_dump(mode="json"))
                ctx.goals = (adopted_goal,)
                ctx.scope_key = dispatch_scope(ctx, ctx.goals)
        except (PlanConflictError, PlanNotFoundError, PermissionError, ValueError):
            return ModelResponse(result=[AIMessage(content="计划状态已变化，当前补充没有应用。请核对最新计划状态。")])
        call_id = uuid4().hex
        action = {"operation": "plan", "resume_plan_id": saved.plan_id, "expected_revision": saved.revision,
                  "retry_nodes": list(dict.fromkeys(item.node_id for item in answers)),
                  "resume_inputs": [item.model_dump(mode="json") for item in answers]}
        return ModelResponse(result=[AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": call_id, "args": {"action": action}}],
            additional_kwargs={"ndt_delivery_validated": True, "ndt_dispatch_scope": ctx.scope_key,
                "ndt_plan_takeovers": {call_id: {"plan_id": saved.plan_id, "goal_id": "g1", "selection": "id"}}})])
    if (ctx.explicit_pending and not (ctx.delegated_calls or ctx.ask_first or ctx.formal_draft) and ctx.lead.plan_store is not None
            and ctx.lead.delegation_enabled and any(tool.name == "ndt_action" for tool in ctx.request.tools)):
        try:
            saved = await ctx.lead.plan_store.read(ctx.pending)
        except (PlanConflictError, PlanNotFoundError, PermissionError):
            saved = None
        if saved and saved.status in {"review_required", "blocked"} and any(row.get("state") == "review_required" for row in saved.results):
            call_id = uuid4().hex
            action = {"operation": "plan", "inspect_plan_id": ctx.pending, "expected_revision": saved.revision}
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": call_id, "args": {"action": action}}],
                additional_kwargs={"ndt_delivery_validated": True, "ndt_dispatch_scope": ctx.scope_key,
                    "ndt_plan_takeovers": {call_id: {"plan_id": ctx.pending, "goal_id": ctx.pending_goal.id, "selection": "id"}}})])


async def prepare_choices(ctx):
    # Validate the model's final declaration before exposing its text.
    ctx.request = ctx.request.override(model_settings={**ctx.request.model_settings, "stream": False})
    if ctx.no_questions:
        ctx.request = select_tools(ctx.request, tools=[tool for tool in ctx.request.tools if tool.name != "ask_clarification"],
            messages=[*ctx.request.messages, HumanMessage(name="draft_constraints", content=
                "用户要求直接交付。把已知数据交给专家，允许缺省的字段按用户要求标待确认。")])
    if ctx.request.tool_choice != "research_review" and (len(ctx.goals) > 1 or ctx.progress and ctx.progress.get("goals")):
        visible = list(ctx.request.messages)
        instructions = [{"goal_id": g.id, "task": g.text, "need": g.need, "output": g.output,
                         "operation": g.operation, "required_rows": g.required_rows, "context": g.worker_context,
                         **({"source_context": g.source_context} if g.source_context else {}),
                         "delivery_requirements": [{"kind": kind, "text": text} for kind, text in g.delivery_requirements
                                                   if text in g.worker_context],
                         "execution_methods": [text for text in g.execution_methods if text in g.worker_context],
                         "depends_on": g.depends_on, "available": g.need != "unavailable" and (ctx.lead.web_search_enabled or not g.web)}
                        for g in ctx.goals if g.id not in ctx.carried_ids]
        ctx.request = ctx.request.override(messages=[*visible, HumanMessage(name="user_goals", content=
            "按下列目标分别验收，委派或计划节点填写对应 user_goal_ids。查询同一主体或用户指定同一来源的多个字段时，用一张工单列全相关 user_goal_ids，共享检索方法、读一次正文，逐项登记引文。独立来源分别派工。"
            "直接委派单个目标时，把下方 task 原文逐字复制到工单的 task，角色和所需工具分别填在对应字段。交付要求与查法属于该目标，不单独派工或增加目标。"
            "public_source 目标明确要求核对官网时，给临时工单分配网页检索和读取，按指定来源取证。"
            "provided_material 目标由工单用 read_conversation_file 按绑定引用读取本轮附件。"
            "目标明确要求读取私人知识库时，给临时工单分配 search_private_knowledge 和 read_private_evidence。按所问原文区间续读同一引用，并交接每段逐字引文及读取编号。"
            "成果标题是显示名称。先用 deliverables 找到实际 deliverable_id 和版本，再按结果读取；不能把标题填为 ID 或猜测版次。"
            "已选择委派的自足目标由临时子智能体完成。"
            "不可用目标由服务端报告缺口，继续完成其余目标。跨目标有 depends_on 时，用同一个执行计划把上游和下游分为独立节点，"
            "使用节点 depends_on 显式传递验收产物。方案和报告正文的产出节点使用对应写作专家。"
            "预览正文的节点无工具时使用 delivery，需读取项目数据、方案或证据时使用 ndt_action_verified，并声明必需的只读操作。"
            "保存或更新节点的 required_operations 填对应的 draft_create 或 draft_update。"
            "无依赖目标可以直接委派。"
            "最终使用 goal_results 逐项目标明确验收状态、该目标答案和属于它的来源。任务绑定不正确时重新按目标编号派工。"
            + ("统一表格由主智能体在验收后生成。子任务只交付所分配的内容，无需等待其他目标的结果。" if ctx.shared_table else "")
            + "\n" + json.dumps(instructions, ensure_ascii=False))])
        if ctx.receipts.failed_public_jobs:
            ctx.request = ctx.request.override(messages=[*ctx.request.messages, HumanMessage(name="research_dispatch_status",
                content="这些目标的检索已停止。优先处理尚未尝试的目标和它们指定的备用来源，再用读到的正文复核各问。"
                "需要续查时沿用已有 research_id 并指定新的执行步骤。\n" + json.dumps({
                    "failed": {rid: sorted(ids) for rid, (ids, _) in ctx.receipts.failed_public_jobs.items()},
                    "untried": {gid: ctx.public_goals[gid] for gid in sorted(ctx.untried_public)}}, ensure_ascii=False))])
    ctx.action_available = ctx.lead.delegation_enabled and any(getattr(tool, "name", None) == "ndt_action" for tool in ctx.request.tools)
    if ctx.coordination_feedback:
        ctx.request = ctx.request.override(messages=[*ctx.request.messages, HumanMessage(name="dependency_coordination", content=ctx.coordination_feedback)])
    ctx.clarification_allowed = any(getattr(tool, "name", None) == "ask_clarification" for tool in ctx.request.tools)
    if (ctx.receipts.partial_web_goals and not ctx.receipts.goal_evidence and not ctx.budget_handoffs and not ctx.formal_draft and set(ctx.delegated_calls) == ctx.receipts.partial_only_calls
            and all(g.web or g.need == "unclassified" for g in ctx.goals) and ctx.request.tool_choice != "research_review"):
        partial_branches = [(gid, key, node, summary) for gid, values in ctx.receipts.partial_web_goals.items()
                            for (key, node), summary in values.items()]
        reviewed = [GoalResult(goal_id=g.id, answer="\n\n".join(dict.fromkeys(v.values())), status="partial",
                               source_call_ids=list(dict.fromkeys(key for key, _ in v)))
                    for g in ctx.goals if (v := ctx.receipts.partial_web_goals.get(g.id))]
        combined, rows = finish_goals(ctx, ctx.goals, FinalDeliveryVerdict(kind="professional", goal_results=reviewed), partial_branches)
        return ModelResponse(result=[AIMessage(content=combined, additional_kwargs={"ndt_delivery": {
            "kind": "professional", "source_call_ids": list(dict.fromkeys(key for r in rows for key in r.source_call_ids)),
            "engineering_approval": False, "research_ids": accepted_research(ctx, rows), "goals": goal_records(ctx, rows)}})])


async def prepare_dispatch(ctx):
    route_tools = {"ndt_action"}
    if ctx.clarification_allowed:
        route_tools.add("ask_clarification")
    routing = [tool for tool in ctx.request.tools if getattr(tool, "name", None) in route_tools]
    ctx.request = select_tools(ctx.request,
        tools=routing, tool_choice="required" if len(routing) > 1 else "ndt_action",
        messages=[*ctx.request.messages, HumanMessage(
            content=(f"本轮请求是正式文稿交付。先调用 ndt_action 委派起草（复杂任务可用 plan），任务中明确要求起草{ctx.document_kind}。未知业务信息留待确认。只有用户明确要求保存时才分配写入任务，否则只交付本轮对话草稿。"
                     if ctx.formal_draft else
                     "本轮用户明确要求查询。必要信息缺失时澄清；信息充分时委派有相应工具的子智能体。"
                     "需要查公共标准库时交标准专家，普通公开事实交临时子智能体。task 只包含原问题及必要核验。"
                     if ctx.explicit_lookup else "本轮需要专业处理。请委派匹配的专家，完整传递用户给出的原文、数值、单位和约束；缺少必要输入时向用户提问。"),
            name="formal_draft_route" if ctx.formal_draft else "explicit_lookup_route",
        )],
    )


async def accept_dispatch(ctx):
    if isinstance(ctx.message, AIMessage) and ctx.report_delivery is not None:
        # Do not let streamed/freeform completion claims outrun the saved body.
        if ctx.message.tool_calls:
            return ModelResponse(result=[ctx.message.model_copy(update={"content": ""})], structured_response=ctx.response.structured_response)
        safe = ctx.message.model_copy(update={"content": ctx.report_delivery["summary"],
            "additional_kwargs": {**ctx.message.additional_kwargs, "report_delivery_gated": True}})
        return ModelResponse(result=[safe], structured_response=ctx.response.structured_response)
    if not isinstance(ctx.message, AIMessage):
        if ctx.eligible_calls:
            await fail_final_response(ctx)
        return ctx.response
    asks = [call for call in ctx.message.tool_calls if call.get("name") == "ask_clarification"]
    if asks and ctx.clarification_allowed and not ctx.review_retry and ctx.request.tool_choice != "research_review":
        # A clarification owns the rest of this user turn. Never execute sibling calls alongside it.
        response_message = clone_ai_message_with_tool_calls(ctx.message, asks[:1], content="")
        selected_question = [question for rows in ctx.available_plan_questions for question in rows
                             if question.get("coordination_version") is None
                             and question["question"] == asks[0].get("args", {}).get("question")]
        if len(selected_question) == 1 and ctx.user_turn_id and asks[0].get("id"):
            response_message = response_message.model_copy(update={"additional_kwargs": {
                **response_message.additional_kwargs, _PLAN_CLARIFICATION: {**selected_question[0],
                    "turn": ctx.user_turn_id, "call_id": asks[0]["id"]}}})
        return ModelResponse(result=[response_message])
    if not ctx.lead.web_search_enabled and ctx.message.tool_calls:
        public_calls = [action for c in ctx.message.tool_calls if c.get("name") == "ndt_action"
                        and isinstance(action := (c.get("args") or {}).get("action"), dict)
                        and (set(action.get("tools") or ()) & WEB_TOOL_NAMES or action.get("research_goals"))]
        if public_calls and len(public_calls) == len(ctx.message.tool_calls) and len(ctx.goals) == 1:
            return ModelResponse(result=[AIMessage(content=WEB_SEARCH_DISABLED_NOTICE, additional_kwargs={"web_search_disabled": True})])
    # Pending plan evidence must be reviewed before the plan can complete.
    review_allowed = bool(ctx.delegated_calls) and ctx.request.tool_choice == "research_review" and any(
        getattr(tool, "name", None) == "research_review" for tool in ctx.request.tools
    )
    def permitted_call(call):
        if call.get("name") == "research_review":
            page = (call.get("args") or {}).get("read_source")
            return review_allowed and (page is None or isinstance(page, dict) and page.get("research_id") in ctx.receipts.review_pages)
        return (
        (call.get("name") == "research_extend" and len(ctx.message.tool_calls) == 1 and not ctx.review_retry
            and (call.get("args") or {}).get("research_id") in ctx.receipts.research_continuations
            and any(tool.name == "research_extend" for tool in ctx.request.tools))
        or (call.get("name") == "read_knowledge_handoff"
            and any(getattr(tool, "name", None) == "read_knowledge_handoff" for tool in ctx.request.tools))
        or (call.get("name") == "read_result" and ctx.control is not None and ctx.control.result_refs is not None
            and any(getattr(tool, "name", None) == "read_result" for tool in ctx.request.tools))
        or (call.get("name") == "ndt_action" and ctx.action_available and not ctx.review_retry
            and not ctx.lookup_review
            and isinstance(call.get("args"), dict)
            and isinstance(call["args"].get("action"), dict)
            and call["args"]["action"].get("operation") in _DRAFT_OPERATIONS))

    direct_batch = (len(ctx.message.tool_calls) > 1 and all(c.get("name") == "ndt_action" for c in ctx.message.tool_calls)
                    and any(map(permitted_call, ctx.message.tool_calls)))
    if not ctx.ask_first and ctx.message.tool_calls and (all(map(permitted_call, ctx.message.tool_calls)) or direct_batch):
        calls = []
        rejected = [(call, "Invalid work order arguments") for call in ctx.message.invalid_tool_calls if call.get("name") == "ndt_action"]
        plan_takeovers = {}
        completed_orders = [ctx.delegated_calls[key]["args"]["action"] for key in ctx.receipts.completed_calls & ctx.bound_calls if key in ctx.delegated_calls]
        finished_orders = completed_orders if len(ctx.goals) > 1 else []
        for call in ctx.message.tool_calls:
            try:
                if not permitted_call(call):
                    raise ValueError("This operation is outside the current delegation scope")
                if call["name"] == "ndt_action":
                    action = bind_dispatch(ctx.goals, call["args"]["action"], supplements=ctx.active_inputs[1:],
                                           supplement_owners=ctx.supplement_owners, continuations=ctx.receipts.research_continuations,
                                           routed=bool(ctx.progress), failed_research=ctx.receipts.failed_public_jobs, untried_public=ctx.untried_public,
                                           standalone_rebind=(not ctx.lead.project_intake and ctx.lead.operations is None
                                                              and not ctx.lead.web_search_enabled and not ctx.standard and not ctx.explicit_lookup
                                                              and not ctx.target_kind and (ctx.formal_draft or not ctx.needs_expert)))
                    adoptions = action.get("adopt_completed", [])
                    if not isinstance(adoptions, list) or any(not isinstance(item, dict) for item in adoptions):
                        raise ValueError("Expected adopted result references")
                    for adopted in adoptions:
                        source = adopted.get("source_call_id")
                        node = next((node for node in action.get("nodes", []) if node.get("node_id") == adopted.get("node_id")), None)
                        if (not isinstance(source, str) or source not in ctx.receipts.completed_calls or source not in ctx.bound_calls
                                or ctx.receipts.result_references.get(source) != adopted.get("result_ref") or node is None
                                or set(node["user_goal_ids"]) != set(ctx.delegated_calls[source]["args"]["action"].get("user_goal_ids", []))):
                            raise ValueError("Adopt only this run's completed original result for the same assigned goals")
                    if action.get("resume_inputs"):
                        reply_record = (await ctx.lead.plan_store.read(action["resume_plan_id"])
                            if ctx.lead.plan_store is not None and ctx.plan_input_reply and ctx.plan_input_reply[0].get("coordination_version") == 1 else None)
                        action = _bind_plan_resume_inputs(action, ctx.plan_input_reply, record=reply_record)
                    if action.get("operation") == "delegate_temporary" and (role := ctx.receipts.research_roles.get(action.get("research_id"))):
                        # A new strategy continues the original temporary worker's grant.
                        action["role"] = role
                    if not ctx.formal_draft and ctx.standard and any(
                        (set(node.get("user_goal_ids") or ()) & (ctx.receipts.searched_standard | ctx.carried_ids))
                        and (node.get("operation") in {"delegate", "delegate_temporary"} or action.get("nodes"))
                        for node in action.get("nodes") or [action]
                    ):
                        raise ValueError("已检索目标须先复核原文。存在可行补查的证据缺口时，请提交 lookup_followup。")
                    if (ctx.standard and not ctx.formal_draft and action.get("operation") in {"delegate", "delegate_temporary"}
                            and not action.get("allow_web") and not action.get("research_id") and not action.get("research_goals")
                            and not action.get("web_research_depth") and not action.get("write_operations")
                            and not (set(action.get("tools") or ()) & WEB_TOOL_NAMES)
                            and all(g.need in {"standard", "unclassified"} for g in ctx.goals if g.id in action["user_goal_ids"])
                            and (action.get("expert") == "ndt-standards-expert"
                                 or (set(action.get("tools") or ()) & STANDARD_SEARCH_OPERATIONS))):
                        # Let the lead decide whether the local evidence warrants a change of source.
                        cue = "\n本阶段只查本地知识库，禁止联网。按目标交接已读依据与缺口。"
                        if not local_sources_only(action["task"]) and len(action["task"]) + len(cue) <= 12000:
                            action["task"] += cue
                    if _NO_PUBLISH.search(ctx.user_text) and any(
                        "result_publish" in (node.get("write_operations") or node.get("required_operations") or ())
                        for node in (action.get("nodes") or [action])
                    ):
                        raise ValueError("用户限制本次不得发布检测结果。")
                    if action.get("operation") in {"delegate", "delegate_temporary"} and action in finished_orders:
                        continue  # A correction to a sibling must not rerun this completed assignment.
                    selected_ids = set(action.get("user_goal_ids", []))
                    if action.get("operation") == "delegate_temporary" and local_answer_component([g for g in ctx.goals if g.id in selected_ids]):
                        prior = [order for order in completed_orders if order.get("operation") == "delegate_temporary"
                                 and selected_ids.intersection(order.get("user_goal_ids", []))]
                        if prior:
                            if action in prior:
                                continue
                            if any(set(order.get("user_goal_ids", [])) != selected_ids
                                   or set(order.get("tools", [])) != set(action.get("tools", [])) for order in prior):
                                raise ValueError("Revise the same assigned local goals with their original tools")
                            ledger = ctx.lead.research_run
                            if ledger is not None and ledger.budget_policy_version is not None:
                                scope = canonical_json_hash(["result_revision", sorted(selected_ids)])
                                if not ledger.reserve_recovery(scope, call["id"]):
                                    raise ValueError("The original result's bounded revision allowance is exhausted")
                                await ledger.persist_budget_reservation()
                            elif len(prior) >= 2 or any(c["name"] == "ndt_action"
                                    and c["args"]["action"].get("operation") == "delegate_temporary"
                                    and selected_ids.intersection(c["args"]["action"].get("user_goal_ids", [])) for c in calls):
                                raise ValueError("The original result has already used its bounded revision")
                    plan_id = action.get("resume_plan_id")
                    if isinstance(plan_id, str) and plan_id in ctx.receipts.adopted_plans:
                        if ctx.task_contract is not None:
                            from app.ndt.task_contract import adopted_plan_goal_ids, bind_plan_adoption
                            saved = await ctx.lead.plan_store.read(plan_id)
                            if action.get("expected_revision") != saved.revision:
                                raise ValueError("Inspect the current plan revision before taking it over")
                            if plan_id in ctx.control.state.get("plan_adoptions", {}):
                                for node in saved.nodes:
                                    adopted_plan_goal_ids(ctx.control, saved, node["node_id"])
                            else:
                                goal_id, selection = takeover_reference(ctx.goals, plan_id)
                                if not goal_id:
                                    raise ValueError("The current request does not explicitly adopt this plan")
                                await bind_plan_adoption(ctx.control, ctx.lead.plan_store, saved,
                                    next(goal for goal in ctx.goals if goal.id == goal_id), selection=selection)
                        plan_takeovers[call["id"]] = ctx.receipts.adopted_plans[plan_id]
                    elif ctx.lead.plan_store is not None and isinstance(plan_id, str) and plan_id not in ctx.receipts.plans_in_turn:
                        saved = await ctx.lead.plan_store.read(plan_id)
                        if action.get("expected_revision") != saved.revision:
                            raise ValueError("Inspect the current plan revision before taking it over")
                        goal_id, selection = takeover_reference(ctx.goals, plan_id)
                        if goal_id:
                            if selection != "id":
                                recent, more = await ctx.lead.plan_store.list(limit=1, offset=0)
                                if not recent or recent[0].plan_id != plan_id or selection == "unique" and more is not None:
                                    raise ValueError("Resolve the previous plan in this project before taking it over")
                            if ctx.task_contract is not None:
                                from app.ndt.task_contract import bind_plan_adoption
                                await bind_plan_adoption(ctx.control, ctx.lead.plan_store, saved,
                                    next(goal for goal in ctx.goals if goal.id == goal_id), selection=selection)
                            plan_takeovers[call["id"]] = {"plan_id": plan_id, "goal_id": goal_id}
                        elif ctx.task_contract is not None or not all(any(g.text in node["task"] for g in ctx.goals) for node in saved.nodes):
                            raise ValueError("The saved plan does not belong to the current goals")
                    call = {**call, "args": {**call["args"], "action": action}}
                calls.append(call)
            except (ValueError, PlanNotFoundError, PlanConflictError) as exc:
                rejected.append((call, str(exc)))
        feedback = None
        if rejected:
            if ctx.control is not None and ctx.task_contract is not None:
                with ctx.control.state_lock:
                    ctx.control.state.setdefault("coordination_audit", []).extend({"kind": "dispatch_rejected",
                        "call_id": rejected_call.get("id"), "arguments": rejected_call.get("args", {}), "reason": error}
                        for rejected_call, error in rejected)
                await ctx.control.persist()
            rejected_actions = [c.get("args", {}).get("action") for c, _ in rejected if isinstance(c.get("args"), dict)]
            recovery = any(isinstance(a, dict) and a.get("resume_plan_id") for a in rejected_actions)
            accepted_orders = [*finished_orders, *(c["args"]["action"] for c in calls if c["name"] == "ndt_action")]
            accepted_ids = {gid for order in accepted_orders if order.get("operation") in {"delegate", "delegate_temporary"}
                            for gid in (order.get("user_goal_ids") or [])}
            accepted_ids.update(gid for ids, _ in ctx.receipts.failed_public_jobs.values() for gid in ids)
            remaining = [{"user_goal_ids": [g.id], "task": worker_scope(g.text)} for g in ctx.goals
                         if g.need != "unavailable" and g.id not in accepted_ids]
            feedback = ("请查阅本项目计划列表、核对目标和最新修订号。若有多个可能的计划，请让用户指明要接手的计划。" if recovery else
                        "工单未执行：" + "、".join(f"{c.get('id')} ({error})" for c, error in rejected)
                        + "。只纠正退回的工单，已派发的独立工单继续执行。待处理目标：" + json.dumps(remaining, ensure_ascii=False))
        if calls:
            if feedback:
                ctx.feedback["dispatch"] = feedback
            else:
                ctx.feedback.pop("dispatch", None)
            # Keep the exact bounded arguments as the sole provider representation.
            metadata = {k: v for k, v in ctx.message.additional_kwargs.items() if k not in {"tool_calls", "function_call"}}
            return ModelResponse(result=[ctx.message.model_copy(update={"content": "", "tool_calls": calls, "invalid_tool_calls": [],
                "additional_kwargs": {**metadata, "ndt_delivery_validated": True, "ndt_dispatch_scope": ctx.scope_key,
                    **({"ndt_plan_takeovers": plan_takeovers} if plan_takeovers else {})}})], structured_response=ctx.response.structured_response)
        if rejected:
            correction = await retry_coordination(ctx, ctx.message, feedback)
            if correction is not None:
                return correction
            if ctx.pending_coordination:
                await fail_final_response(ctx)

async def dispatch_node(state, runtime: Runtime[TurnContext]):
    ctx = runtime.context
    if ctx.dispatch_decision:
        # Intake has already paid for the decision. Compile authorized actions
        # without entering the model a second time in the same admission.
        try:
            ctx.reply = await initial_dispatch(ctx)
        except ValueError as exc:
            ctx.reply = await retry_coordination(ctx, ctx.message, str(exc)[:500])
            if ctx.reply is None:
                await fail_final_response(ctx)
    elif not ctx.delegated_calls and ctx.action_available:
        await prepare_dispatch(ctx)
    return {"ndt_stage": "dispatch"}

async def initial_dispatch(ctx):
    """Bind deterministic local, report, adoption and source work to the issued goals."""
    selected = ctx.goals
    decision, adopted_at_intake = ctx.dispatch_decision, ctx.adoption
    calls = []
    dispatch = {}
    if adopted_at_intake is not None:
        candidate, selection = adopted_at_intake
        call_id = ctx.message.tool_calls[0]["id"]
        calls = [{"name": "ndt_action", "id": call_id, "args": {"action": {
            "operation": "plan", "inspect_plan_id": candidate.plan_id, "expected_revision": candidate.revision}}}]
        dispatch = {"ndt_dispatch_scope": dispatch_scope(ctx, selected), "ndt_delivery_validated": True,
            "ndt_plan_takeovers": {call_id: {"plan_id": candidate.plan_id, "goal_id": selected[0].id, "selection": selection}}}
    elif (ctx.coordination_version == 1 and not getattr(ctx.lead.operations, "preview_only", False)
          and (plan := independent_answer_plan(selected))):
        action = bind_dispatch(selected, plan, supplements=ctx.active_inputs[1:],
            supplement_owners=clarification_owners(selected, ctx.original_goal, ctx.clarification_prompts), routed=True)
        calls = [{"name": "ndt_action", "id": ctx.message.tool_calls[0]["id"], "args": {"action": action}}]
    elif (ctx.coordination_version is None and len(selected) == 1 and selected[0].direct
          or ctx.coordination_version == 1 and local_answer_component(selected)):
        # The issued contract already identifies this bounded local work.
        # Bind its goals once instead of asking the model to reconstruct IDs.
        input_tools = ["read_conversation_file"] if any(goal.input_refs for goal in selected) else []
        if any((goal.delivery_target or {}).get("kind") == "conversation_file" for goal in selected):
            input_tools.append("write_conversation_file")
        action = bind_dispatch(selected, {"operation": "delegate_temporary",
            "task": "\n".join(worker_scope(goal.text) for goal in selected),
            "role": "临时任务执行者", "tools": input_tools, "user_goal_ids": [goal.id for goal in selected]},
            supplements=ctx.active_inputs[1:], supplement_owners=clarification_owners(selected, ctx.original_goal, ctx.clarification_prompts),
            routed=ctx.coordination_version == 1)
        calls = [{"name": "ndt_action", "id": ctx.message.tool_calls[0]["id"], "args": {"action": action}}]
    elif (ctx.action_available and not getattr(ctx.lead.operations, "preview_only", False)
          and shared_private_document(selected)):
        action = bind_dispatch(selected, {"operation": "delegate_temporary", "role": "私人资料核验",
            "task": "\n".join(worker_scope(goal.text) for goal in selected),
            "tools": ["search_private_knowledge", "read_private_evidence"],
            "user_goal_ids": [goal.id for goal in selected]},
            supplements=ctx.active_inputs[1:], supplement_owners=clarification_owners(selected, ctx.original_goal, ctx.clarification_prompts),
            routed=True)
        calls = [{"name": "ndt_action", "id": ctx.message.tool_calls[0]["id"], "args": {"action": action}}]
        dispatch = {"ndt_dispatch_scope": dispatch_scope(ctx, selected), "ndt_delivery_validated": True}
    elif (ctx.lead.web_search_enabled and not ctx.local_only and not getattr(ctx.lead.operations, "preview_only", False)
          and (catalog := shared_catalog_context(selected)) and (catalog_tools := shared_catalog_tools(catalog))):
        action = bind_dispatch(selected, {"operation": "delegate_temporary", "role": "国家标准目录字段核验",
            "task": "\n".join(worker_scope(goal.text) for goal in selected), "tools": catalog_tools,
            "user_goal_ids": [goal.id for goal in selected]},
            supplements=ctx.active_inputs[1:], supplement_owners=clarification_owners(selected, ctx.original_goal, ctx.clarification_prompts),
            routed=True)
        calls = [{"name": "ndt_action", "id": ctx.message.tool_calls[0]["id"], "args": {"action": action}}]
        dispatch = {"ndt_dispatch_scope": dispatch_scope(ctx, selected), "ndt_delivery_validated": True}
    elif (not ctx.lead.legacy and len(selected) == 1 and selected[0].web and selected[0].output == "answer"
          and selected[0].operation == "read" and ctx.lead.web_search_enabled and ctx.lead.standard_web_available
          and not (ctx.local_only or ctx.standard or ctx.formal_draft or ctx.targets or ctx.clarification_prompts
                   or selected[0].input_refs or selected[0].delivery_target or selected[0].context
                   or selected[0].execution_methods or selected[0].delivery_requirements)
          and not getattr(ctx.lead.operations, "preview_only", False)
          and (scope := worker_scope(selected[0].text)) and len(scope) <= 500):
        # A single public read already specifies its entire authorized scope.
        action = bind_dispatch(selected, {"operation": "delegate_temporary", "role": "公开资料核验",
            "task": scope, "tools": sorted(WEB_TOOL_NAMES), "research_goals": [scope],
            "user_goal_ids": [selected[0].id]}, routed=True)
        calls = [{"name": "ndt_action", "id": ctx.message.tool_calls[0]["id"], "args": {"action": action}}]
        dispatch = {"ndt_dispatch_scope": dispatch_scope(ctx, selected), "ndt_delivery_validated": True}
    elif (isinstance(ctx.lead.operations, NdtTools) and not ctx.lead.operations.preview_only
          and (local_candidates := standard_candidate_group(selected))):
        action = bind_dispatch(selected, {"operation": "delegate", "expert": "ndt-standards-expert",
            "task": "\n".join(worker_scope(goal.text) for goal in selected), "user_goal_ids": list(local_candidates.ids)},
            supplements=ctx.active_inputs[1:], supplement_owners=clarification_owners(selected, ctx.original_goal, ctx.clarification_prompts), routed=True)
        calls = [{"name": "ndt_action", "id": ctx.message.tool_calls[0]["id"], "args": {"action": action}}]
        dispatch = {"ndt_dispatch_scope": dispatch_scope(ctx, selected), "ndt_delivery_validated": True}
    elif (ctx.action_available and not getattr(ctx.lead.operations, "preview_only", False)
          and public_clause_reads(selected)):
        for goal in selected:
            action = bind_dispatch(selected, {"operation": "delegate_temporary", "role": "公共标准条款核验",
                "task": worker_scope(goal.text), "tools": ["search_public_standards", "read_public_standard"],
                "user_goal_ids": [goal.id]}, supplements=ctx.active_inputs[1:],
                supplement_owners=clarification_owners(selected, ctx.original_goal, ctx.clarification_prompts), routed=True)
            calls.append({"name": "ndt_action", "id": uuid4().hex, "args": {"action": action}})
        dispatch = {"ndt_dispatch_scope": dispatch_scope(ctx, selected), "ndt_delivery_validated": True}
    elif (ctx.lead.project_intake and isinstance(ctx.lead.operations, NdtTools) and not ctx.lead.operations.preview_only
          and ctx.lead.approval_middleware is not None):
        from app.ndt.inspection_workflow import inspection_stage_goals

        stage_goals = inspection_stage_goals(selected)
        goal = selected[0] if len(selected) == 1 else stage_goals.get("report")
        route = next((item for item in decision.goals if goal and item.task == goal.text), None)
        if route and goal.need in {"project", "expert"} and goal.output == "report" and goal.operation in {"preview", "create"}:
            if stage_goals:
                route = route.model_copy(update={"analysis_from_conversation": False,
                    "inspection_path": "full_inspection" if "plan" in stage_goals else "analyze_originals"})
            action, gap = await ctx.lead._inspection_report_action(
                goal, route, ctx.active_inputs[1:], ctx.user_text, stage_goals=stage_goals,
            )
            if action is not None:
                calls = [{"name": "ndt_action", "id": ctx.message.tool_calls[0]["id"], "args": {"action": action}}]
                dispatch = {"ndt_dispatch_scope": dispatch_scope(ctx, selected), "ndt_delivery_validated": True}
            elif gap and len(selected) == 1:
                rows = [GoalResult(goal_id=goal.id, status="gap", answer=gap)]
                ctx.goals = selected
                return await reviewed_reply(ctx, ctx.message, "professional", gap, rows)
    if calls and (not ctx.lead.legacy or ctx.coordination_version == 1):
        dispatch = {**dispatch, "ndt_dispatch_scope": dispatch_scope(ctx, selected), "ndt_delivery_validated": True}
    ctx.intake_ids = [call["id"] for call in calls]
    if not calls:
        ctx.next_stage = "dispatch"
    return ModelResponse(result=[AIMessage(content="", tool_calls=calls, usage_metadata=ctx.message.usage_metadata,
        additional_kwargs=dispatch)])
