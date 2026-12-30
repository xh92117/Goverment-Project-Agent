import json
from uuid import uuid4

from langchain.agents.middleware.types import ModelResponse
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.runtime import Runtime
from pydantic import ValidationError

from app.ndt.delivery_goals import GoalResult, local_answer_component, shared_table_requirements
from app.ndt.json_utils import canonical_json_hash
from app.ndt.model_call import ServerResponse, locked_tool, select_tools
from app.ndt.orchestrator.composition import dispatch_composition
from app.ndt.orchestrator.documents import _VERSION_GAP, _document_goal_kind
from app.ndt.orchestrator.inputs import _DELEGATION_UNAVAILABLE, _ENGINEERING_CONTENT, _LOOKUP_UNAVAILABLE, _REPORT_PUBLICATION_NEEDED
from app.ndt.orchestrator.intake import allowed_text, check_direct_answer
from app.ndt.orchestrator.outcomes import apply_quality, bind_composition_citations, finish_goals, goal_records, reviewed_reply
from app.ndt.orchestrator.plans import _completed_read_only_plan_answer
from app.ndt.orchestrator.protocols import FinalDeliveryVerdict, _lookup_followup_action
from app.ndt.orchestrator.retries import can_retry_review, fail_final_response, retry_coordination, retry_review
from app.ndt.orchestrator.state import TurnContext
from app.ndt.tools import NdtTools
from app.ndt.web_access import WEB_SEARCH_DISABLED_NOTICE


async def prepare_delivery(ctx):
    ctx.shared_table = shared_table_requirements(ctx.goals)
    completed_public = {gid for (gid, _, _), facts in ctx.receipts.goal_evidence.items()
                        if any(f["status"] == "completed" for f in facts)} - ctx.receipts.reviewed_web_gaps.keys()
    ctx.composition_targets = [g for g in ctx.goals if g.id in completed_public and g.web and g.output == "answer"
        and (g.delivery_target or {}).get("kind", "message") == "message" and not (g.input_refs or g.depends_on)]
    ctx.composition_required = {gid for descriptor in ctx.composition_marks.values() for gid in descriptor.get("goal_ids", [])}
    ctx.composition_required.update(g.id for g in ctx.goals if g.web and any(
        kind == "output" and ctx.shared_table.get(text, text) for kind, text in g.delivery_requirements))
    ctx.composition_ids = [g.id for g in ctx.composition_targets]
    ctx.composition_projection = None
    # A projected subset cannot deliver a table that also contains other goals.
    if (ctx.task_contract is not None and ctx.lead.research_run is not None and ctx.composition_targets
            and (not ctx.shared_table or len(ctx.composition_targets) == len(ctx.goals))
            and not (ctx.ask_first or ctx.receipts.pending_evidence or ctx.receipts.unsettled_goals) and ctx.request.tool_choice != "research_review"):
        source_calls = {(key, node) for gid, key, node in ctx.receipts.goal_evidence if gid in ctx.composition_ids}
        references = list({canonical_json_hash(ctx.receipts.composition_sources[key]): ctx.receipts.composition_sources[key]
                           for key in sorted(source_calls, key=lambda pair: (pair[0], pair[1] or "")) if key in ctx.receipts.composition_sources}.values())
        try:
            identity = tuple(ctx.task_contract["scope"].get(k) for k in ("owner", "thread_id", "project_id"))
            ctx.composition_projection = ctx.lead.research_run.composition_projection(
                identity, ctx.scope_key, ctx.goals, references, ctx.composition_ids)
        except PermissionError:
            pass

    ctx.composition_action_available = ctx.lead.delegation_enabled and any(
        getattr(t, "name", None) == "ndt_action" for t in ctx.request.tools)
    if ctx.composition_projection is not None and not ctx.composition_marks:
        if composed := await dispatch_composition(ctx):
            return composed

    ctx.report_delivery = None
    if ctx.lead.operations is not None and ctx.wrote_document:
        reviewed = await ctx.lead.operations.review_report_delivery({"delegation_receipt": {"actions": ctx.receipts.report_actions}})
        ctx.report_delivery = reviewed.get("report_delivery")
    ctx.needs_expert = (not ctx.direct_request and (ctx.lead.mode in {"plan", "analysis", "report"}
                    or bool(_ENGINEERING_CONTENT.search(ctx.local_text)) or any(g.need in {"standard", "project", "expert"} for g in ctx.goals)))
    ctx.budget_handoffs = bool(ctx.receipts.limited_jobs) or any(not task.active and task.needs_budget_decision()
        for ref in ctx.receipts.research_continuations if ctx.lead.research_run is not None and (task := ctx.lead.research_run.tasks.get(ref)))
    ctx.structured_delivery = ctx.report_delivery is None and not ctx.ask_first and (
        ctx.delivered or ctx.budget_handoffs or ctx.receipts.partial_only_calls or ctx.lookup_history or (ctx.progress and ctx.delegated_calls) or (ctx.explicit_lookup and ctx.receipts.plan_calls_with_results) or
        (not ctx.formal_draft and not ctx.explicit_lookup and not ctx.needs_expert and not ctx.corrected))
    ctx.completed_goal_ids = {gid for gid, key, _, _ in ctx.receipts.goal_branches if key in ctx.receipts.completed_calls and key in ctx.bound_calls}
    ctx.reusable_results = [{"source_call_id": key, "result_ref": ref,
                         "user_goal_ids": list(ctx.delegated_calls[key]["args"]["action"].get("user_goal_ids", []))}
                        for key, ref in ctx.receipts.result_references.items() if key in ctx.receipts.completed_calls and key in ctx.bound_calls]
    reusable_goal_ids = {gid for result in ctx.reusable_results for gid in result["user_goal_ids"]}
    ctx.pending_coordination = (ctx.coordination_version == 1 and any(
        goal.need != "unavailable" and (not goal.web or ctx.lead.web_search_enabled)
        and goal.id not in ctx.completed_goal_ids and reusable_goal_ids.intersection(goal.depends_on) for goal in ctx.goals))
    if ctx.pending_coordination:
        # A final-format correction cannot prohibit the unfinished business
        # handoff. Its separate persisted recovery scope remains bounded.
        ctx.review_retry = None
    ctx.lookup_review = (ctx.standard and bool(ctx.receipts.searched_standard) and ctx.structured_delivery and not ctx.formal_draft
                     and not ctx.receipts.pending_evidence and not ctx.receipts.unsettled_goals and ctx.lead.delegation_enabled
                     and getattr(ctx.lead.operations, "preview_only", False) is not True
                     and all(g.id in ctx.receipts.searched_standard or g.id in ctx.standard_web_goals or g.need == "unavailable"
                             or any(g.id == gid for gid, *_ in ctx.receipts.goal_branches) for g in ctx.goals))
    ctx.expected_kind = ctx.target_kind or ("report" if getattr(ctx.lead.operations, "preview_only", False) is True else None)

    ctx.project_documents = None
    if ctx.receipts.saved_documents and isinstance(ctx.lead.operations, NdtTools):
        ctx.project_documents = await ctx.lead.operations.datasets.projects.list_deliverable_heads(ctx.lead.operations.project_id)

    ctx.review_labels = (await ctx.lead.operations.quality_dataset_labels(ctx.receipts.expert_handoffs.values())
                     if ctx.receipts.expert_handoffs and isinstance(ctx.lead.operations, NdtTools) else {})


async def resolve_ready_results(ctx):
    if (ctx.receipts.capability_gaps.keys() == {g.id for g in ctx.goals} and not ctx.receipts.completed_calls and not ctx.receipts.unsettled_goals
            and not ctx.receipts.goal_evidence and not ctx.receipts.pending_evidence and ctx.request.tool_choice != "research_review"):
        answer, rows = finish_goals(ctx, ctx.goals, FinalDeliveryVerdict(kind="professional"), [])
        return await reviewed_reply(ctx, AIMessage(content="", usage_metadata={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}),
                                    "professional", answer, rows)

    ctx.coordination_feedback = (
        "仍有依赖目标尚未执行。已完成的原工单不得重新执行。先复核已读完整原成果，"
        "用同一 plan 的 adopt_completed 引用 source_call_id、原样 result_ref、node_id 和具体 review_note，"
        "其余节点显式 depends_on 对应采用节点；不得复制正文或自填完成状态。已完成来源："
        + json.dumps(ctx.reusable_results, ensure_ascii=False)) if ctx.pending_coordination else ""

    ctx.resumed_plan_completed = ctx.receipts.resumed_plan_completions.keys() & ctx.receipts.completed_calls
    if (ctx.summary_goal and not (ctx.formal_draft or ctx.standard or ctx.current_fact or ctx.receipts.evidence_review_calls or ctx.receipts.unsettled_goals
                              or ctx.receipts.pending_evidence or ctx.receipts.plan_reviews or ctx.ask_first or ctx.review_retry)
            and ctx.request.tool_choice != "research_review" and not getattr(ctx.lead.operations, "preview_only", False)):
        for key in reversed(ctx.receipts.reviewed_plan_bodies):
            if key not in ctx.receipts.completed_calls:
                continue
            action = ctx.delegated_calls[key]["args"]["action"]
            originals = ctx.receipts.reviewed_plan_bodies[key]
            if (action.get("resume_plan_id") not in ctx.receipts.summary_plans or not action.get("reviewed_nodes")
                    or originals.keys() != {g.id for g in ctx.goals}):
                continue
            # Every branch, including the sole synthesis, has already
            # received a hash-bound lead decision. Do not ask for a rewrite.
            draft = FinalDeliveryVerdict(kind="professional", goal_results=[
                GoalResult.model_construct(goal_id=g.id, answer=originals[g.id], source_call_ids=[key]) for g in ctx.goals])
            answer, rows = finish_goals(ctx, ctx.goals, draft, ctx.receipts.goal_branches)
            if answer == originals[ctx.summary_goal.id] and all(row.status == "completed" for row in rows):
                return await reviewed_reply(ctx, AIMessage(content=""), "professional", answer, rows)
    if (len(ctx.resumed_plan_completed) == 1 and len(ctx.goals) == 1 and ctx.lead.plan_store is not None
            and not (ctx.formal_draft or ctx.standard or ctx.current_fact or ctx.receipts.evidence_review_calls or ctx.receipts.unsettled_goals or ctx.receipts.pending_evidence)
            and ctx.request.tool_choice != "research_review" and getattr(ctx.lead.operations, "preview_only", False) is not True):
        call_id = next(iter(ctx.resumed_plan_completed))
        plan_id, revision = ctx.receipts.resumed_plan_completions[call_id]
        supplied = ctx.plan_input_reply[1] if ctx.plan_input_reply and ctx.plan_input_reply[0]["plan_id"] == plan_id else None
        answer = await _completed_read_only_plan_answer(ctx.lead.plan_store, plan_id, revision, supplied=supplied)
        if answer:
            # Accepted plan bodies were re-read and checked individually. Project registration
            # versions do not describe saved documents from other parts of the request.
            row = GoalResult(goal_id=ctx.goals[0].id, answer=answer, source_call_ids=[call_id])
            return await reviewed_reply(ctx, AIMessage(content=""), "professional", answer, [row])

    if (ctx.coordination_version is None and ctx.ordinary_draft_review and not ctx.ask_first and not ctx.receipts.unsettled_goals and ctx.request.tool_choice != "research_review"
            and len(ctx.receipts.formal_calls) == 1 and (call_id := next(iter(ctx.receipts.formal_calls))) in ctx.receipts.ordinary_drafts):
        # The authenticated text-only artifact is already the requested draft.
        # Reuse the usual goal grounding before returning its exact body.
        draft = FinalDeliveryVerdict(kind="formal_document", goal_results=[
            GoalResult(goal_id=ctx.goals[0].id, answer=ctx.receipts.ordinary_drafts[call_id], source_call_ids=[call_id])])
        answer, rows = finish_goals(ctx, ctx.goals, draft, ctx.receipts.goal_branches)
        if rows[0].status == "completed" and answer == ctx.receipts.ordinary_drafts[call_id]:
            return await reviewed_reply(ctx, AIMessage(content=""), "formal_document", answer, rows)

    resolved_standard_web = any(fact["status"] == "completed" for facts in ctx.receipts.goal_evidence.values() for fact in facts)
    if (len(ctx.goals) == 1 and (not ctx.lookup_history or resolved_standard_web)
            and ctx.report_delivery is None and ctx.request.tool_choice != "research_review"
            and not ctx.receipts.unsettled_goals and (ctx.receipts.standard_gaps or ctx.standard_web_goals and ctx.receipts.goal_evidence)):
        answer, rows = finish_goals(ctx, ctx.goals, FinalDeliveryVerdict(kind="professional"), ctx.receipts.goal_branches)
        reply = await reviewed_reply(ctx, AIMessage(content=""), "professional", answer, rows)
        if not ctx.lead.web_search_enabled and not ctx.local_only and ctx.receipts.standard_gaps:
            reply.result[-1].additional_kwargs["web_search_disabled"] = True
        return reply
    if len(ctx.goals) == 1 and ctx.report_delivery is None and ctx.request.tool_choice != "research_review":
        goal = ctx.goals[0]
        if ctx.receipts.pinned_report_plan_failed and not any(bodies.get("report") for bodies in ctx.receipts.documents.values()):
            published = any(a.get("operation") == "result_publish" and a.get("state") == "succeeded"
                            and (a.get("output_refs") or {}).get("published_result_id") for a in ctx.receipts.report_actions)
            answer = ("本轮已确认发布分析结果，报告正文尚未完成。已保留发布和执行记录。"
                      if published else "本轮未能完成绑定分析结果的报告流程。已保留执行记录。")
            rows = [GoalResult(goal_id=goal.id, status="gap", answer=answer)]
            return await reviewed_reply(ctx, AIMessage(content=""), "professional", answer, rows)
        if (goal.output == "report" and goal.operation in {"preview", "create", "update"}
                and ctx.receipts.report_source_reads.get(goal.id) is False and goal.id not in ctx.receipts.unsettled_goals
                and not any(bodies.get("report") for bodies in ctx.receipts.documents.values())):
            # An authenticated empty project read explains the missing document.
            # Preserve verified bodies and all write-delivery/recovery checks above.
            rows = [GoalResult(goal_id=goal.id, status="gap", answer=_REPORT_PUBLICATION_NEEDED)]
            return await reviewed_reply(ctx, AIMessage(content=""), "professional", _REPORT_PUBLICATION_NEEDED, rows)

    ctx.quality_goals = {gid for (gid, _, _), h in ctx.receipts.expert_handoffs.items() if h.quality_review}
    if (ctx.quality_goals == {g.id for g in ctx.goals} and not ctx.receipts.evidence_review_calls and not ctx.receipts.pending_evidence and not ctx.receipts.unsettled_goals and ctx.report_delivery is None
            and ctx.request.tool_choice != "research_review" and not ctx.formal_draft and not ctx.standard and not any(g.web for g in ctx.goals)):
        rows = [GoalResult(goal_id=g.id, status="gap", answer=g.gap) for g in ctx.goals]
        return await reviewed_reply(ctx, AIMessage(content=""), "professional", "", rows)


async def prepare_submission(ctx):
    shared_table_ready = bool(ctx.shared_table) and not (ctx.receipts.pending_evidence or ctx.receipts.unsettled_goals or ctx.receipts.evidence_review_calls) and {
        gid for gid, key, node, _ in ctx.receipts.goal_branches if node is None and key in ctx.receipts.completed_calls and key in ctx.bound_calls
        and ctx.delegated_calls[key]["args"]["action"]["operation"] == "delegate_temporary"
    } == {g.id for g in ctx.goals}
    professional_calls = ctx.receipts.completed_calls | ctx.receipts.reviewed_research_calls | ctx.receipts.partial_only_calls
    review_sources = {"formal_document": sorted(ctx.receipts.formal_calls), "professional": sorted(professional_calls)}
    if len(ctx.goals) > 1:
        citations = ctx.receipts.formal_calls if ctx.formal_draft else professional_calls
        review_sources = {goal.id: sorted({key for gid, key, _, _ in ctx.receipts.goal_branches if gid == goal.id and key in citations})
                          for goal in ctx.goals if goal.id not in ctx.carried_ids}
    pending = [{"goal_id": goal.id, "task": goal.text, "source_call_ids": review_sources[goal.id]}
               for goal in ctx.goals if goal.id not in ctx.carried_ids] if ctx.prior_review else []
    review_tools = [tool for tool in ctx.request.tools if (not ctx.review_retry or tool.name == "read_knowledge_handoff")
                    and (not ctx.lookup_review or tool.name in {"ask_clarification", "read_knowledge_handoff"})]
    resume_delivery_ready = bool(ctx.resumed_plan_completed) and not (ctx.lookup_review or ctx.receipts.unsettled_goals or ctx.receipts.pending_evidence)
    local_revision = bool(ctx.receipts.result_references) and ctx.action_available and local_answer_component(ctx.goals)
    delivery_only = ctx.review_retry or (ctx.ordinary_draft_review or shared_table_ready or resume_delivery_ready) and not local_revision
    if (not ctx.lead.legacy and ctx.direct_request and len(ctx.goals) == 1 and ctx.completed_goal_ids
            and not (ctx.receipts.result_references or ctx.receipts.unsettled_goals or ctx.receipts.pending_evidence or ctx.receipts.evidence_review_calls)):
        delivery_only = True
    if delivery_only:
        review_tools = []
    ctx.request = select_tools(ctx.request, tools=[*review_tools, ctx.lead.delivery_tool], tool_choice=ctx.lead.delivery_tool.name if delivery_only else "required")
    ctx.request = ctx.request.override(messages=[*ctx.request.messages, HumanMessage(name="lead_delivery_contract", content=
            "这是主审交付阶段。按当前目标逐项核对已完成的子任务结果，用当前交付工具提交复核。"
            "多项目标使用 goal_results。可核验的目标填写 answer 并引用本项目标的回执；缺证据的目标写 gap，省略 answer，source_call_ids 留空。"
            + ("每项 answer 只填该项目标的答案。各自引用下方实际交付的回执；服务端会将逐项复核后的答案呈现在同一张表中。"
               if shared_table_ready else "")
            + ("标准目标逐项核对已读原文是否直接支撑所问事项及适用条件。关键证据不足且有可行的授权来源时，"
               "派发只针对该缺口的补查。缺的是用户才能提供的工程事实时，提出具体澄清。" if ctx.standard and not ctx.review_retry else "")
            + ("一旦已读证据满足目标，立即提交该目标的 completed。需要补查时，用 goal_results 提交各目标当前结论，"
               "并在 lookup_followup 指定一个 partial 或 gap 目标、具体缺口、查询和来源。"
               "本地补查沿用已用过的库范围。公开联网查询只填写该目标原文中的片段。" if ctx.lookup_review and not ctx.review_retry else "")
            + ("仅补交最终复核，直接使用已取得的回执。" if ctx.review_retry else "")
            + ("上次复核未通过：" + str(ctx.review_retry.get("reason", ""))
               if isinstance(ctx.review_retry, dict) and ctx.review_retry.get("reason") else "")
             + ("必答目标遇到工具额度边界。根据已取得的证据选择补派、换来源或交付缺口。网页续派沿用原 research_id，"
                "普通工具按原权限和每批上限委派清晰的新步骤。受限任务：" + json.dumps(ctx.receipts.limited_jobs, ensure_ascii=False)
                if ctx.budget_handoffs and not ctx.review_retry else "")
            + (f"补审使用 kind={ctx.prior_review.kind}，只提交下列待核对目标，使用每项列出的回执："
               + json.dumps(pending, ensure_ascii=False) + "。" if ctx.prior_review else "")
            + ("普通通知或信函直接用 answer 提交正文，并引用已完成的起草回执。使用 kind=formal_document。"
               if ctx.ordinary_draft_review else "本轮正式文稿使用 kind=formal_document，正文沿用交接中的文档边界和原文。" if ctx.formal_draft else
               "本轮使用 kind=professional。" if ctx.explicit_lookup or ctx.needs_expert else "")
            + "source_call_ids 使用下面已匹配的工具调用编号，不能填写工具返回的 action_id："
            + json.dumps(review_sources, ensure_ascii=False))])
    if ctx.control is not None and ctx.control.result_refs is not None and ctx.receipts.result_references:
        from app.ndt.contract_delivery import result_review_context
        review_refs = {key: ref for key, ref in ctx.receipts.result_references.items() if key in ctx.receipts.completed_calls and key in ctx.bound_calls}
        context = await result_review_context(ctx.control, review_refs, ctx.goals)
        if local_revision and not delivery_only:
            context = ("先根据原请求独立核对，再对照实际正文。把每条例外、后续变更与被替代的条件配对，"
                        "按最终有效状态复算，检查边界值、同值排序、遗漏和互斥项。"
                        "review_note 写明决定结论的条件和复算结果，不得把子任务摘要当成独立证据。"
                        "发现正文错误时用 ndt_action 在原范围内修订，不要仅在复核说明或 answer 中改正。") + context
        if ctx.valid_compositions:
            context += "\n下列是同一组合工单的已核验事实，逐项核对正文与原交付格式、来源和引文。"
            context += "若正文需要修正，用goal_results提交partial/gap并在review_note写具体修正，沿原额度修订。"
            context += json.dumps(ctx.valid_compositions, ensure_ascii=False)
        ctx.request = ctx.request.override(messages=[*ctx.request.messages, HumanMessage(name="result_review", content=context)])
        reads = ctx.control.state.get("result_refs", {}).get("reads", {})
        if any(reads.get(ref["ref_id"], 0) < ref["total_chars"] for ref in review_refs.values()):
            tools = [tool for tool in ctx.request.tools if tool.name != "read_result"]
            ctx.request = select_tools(ctx.request, tools=[*tools, ctx.control.result_refs.reader_tool()], tool_choice="required")


async def accept_submission(ctx):
    if (not ctx.mixed_web and not ctx.lead.web_search_enabled and not ctx.formal_draft and not ctx.delivered and not ctx.standard and not ctx.receipts.blockers and isinstance(ctx.message, AIMessage)
            and not ctx.message.tool_calls and "联网搜索" in ctx.message.text and any(word in ctx.message.text for word in ("开启", "打开"))):
        return ModelResponse(result=[ctx.message.model_copy(update={"content": WEB_SEARCH_DISABLED_NOTICE,
            "additional_kwargs": {**ctx.message.additional_kwargs, "web_search_disabled": True}})])
    if isinstance(ctx.message, AIMessage) and ctx.message.additional_kwargs.get("knowledge_review_stopped"):
        return ctx.response
    partial_calls = set()
    if isinstance(ctx.message, AIMessage):
        # The inner knowledge middleware owns these fields and never trusts
        # provider-supplied metadata about source availability.
        blocked = set(ctx.message.additional_kwargs.get("knowledge_unavailable_call_ids", []))
        ctx.receipts.evidence_reviewed = True
        ctx.receipts.unavailable_reviews.update((key, node) for _, key, node in ctx.receipts.expert_handoffs if key in blocked)
        ctx.receipts.unavailable_reviews.update((reason.get("call_id"), reason.get("node_id"))
                                   for reason in ctx.message.additional_kwargs.get("knowledge_unresolved", []))
        partial_calls = ctx.receipts.plan_calls_with_results.intersection(ctx.message.additional_kwargs.get("knowledge_partial_call_ids", [])) - blocked
        if blocked or partial_calls:
            ctx.receipts.completed_calls.difference_update(blocked | partial_calls)
            ctx.receipts.formal_calls.difference_update(blocked | partial_calls)
            ctx.receipts.reviewed_research_calls.difference_update(blocked | partial_calls)
    partial_calls.intersection_update(ctx.receipts.trusted_calls)
    ctx.eligible_calls = ctx.receipts.formal_calls if ctx.formal_draft else ctx.receipts.completed_calls | ctx.receipts.reviewed_research_calls
    allowed_nodes = ctx.message.additional_kwargs.get("knowledge_available_nodes", {}) if isinstance(ctx.message, AIMessage) else {}
    def available_node(key, node):
        return key not in partial_calls or node in allowed_nodes.get(key, ())
    available_calls = ctx.receipts.completed_calls | ctx.receipts.reviewed_research_calls | partial_calls | ctx.receipts.partial_only_calls
    ctx.available_branches = [b for b in ctx.receipts.goal_branches if b[1] in available_calls and available_node(b[1], b[2])]
    if isinstance(ctx.message, AIMessage) and any(call.get("name") == ctx.lead.delivery_tool.name for call in ctx.message.tool_calls):
        try:
            if (len(ctx.message.tool_calls) != 1 or ctx.message.invalid_tool_calls or not ctx.structured_delivery
                    or not ctx.lead.legacy and not any(t.name == ctx.lead.delivery_tool.name for t in ctx.request.tools)):
                raise ValueError("Unexpected delivery declaration")
            declaration = FinalDeliveryVerdict.model_validate(ctx.message.tool_calls[0]["args"])
            if ctx.control is not None and ctx.control.result_refs is not None and ctx.receipts.result_references:
                from app.ndt.contract_delivery import resolve_result_review
                declaration = await resolve_result_review(ctx.control, declaration, ctx.receipts.result_references, ctx.goals)
                if ctx.valid_compositions:
                    declaration = declaration.model_copy(update={"goal_results": [
                        bind_composition_citations(ctx, row) for row in declaration.goal_results]})
            if ctx.ordinary_draft_review and ctx.eligible_calls:
                declaration = declaration.model_copy(update={"kind": "formal_document"})
            if declaration.goal_results:
                if len(ctx.goals) == 1 and (len(declaration.goal_results) != 1 or declaration.goal_results[0].goal_id != ctx.goals[0].id):
                    raise ValueError("Single goal delivery has unexpected sections")
                ids = list(dict.fromkeys(key for item in declaration.goal_results for key in item.source_call_ids))
                declaration = declaration.model_copy(update={"source_call_ids": ids,
                    "answer": "\n\n".join(item.answer for item in declaration.goal_results)})
            if ((ctx.prior_review is not None and declaration.kind != ctx.prior_review.kind)
                    or (ctx.formal_draft and declaration.kind != "formal_document")
                    or (ctx.explicit_lookup and declaration.kind != "professional")):
                raise ValueError("Delivery kind does not match the current request")
            available = ctx.receipts.formal_calls if declaration.kind == "formal_document" else available_calls
            if declaration.kind == "general" and (ctx.needs_expert or ctx.explicit_lookup or ctx.formal_draft):
                raise ValueError("Professional goals need a professional review")
            if not declaration.goal_results and len(ctx.goals) == 1:
                if not declaration.answer.strip() or not declaration.source_call_ids or not set(declaration.source_call_ids) <= available:
                    raise ValueError("Review requires a completed delegation")
                declaration = declaration.model_copy(update={"goal_results": [
                    GoalResult(goal_id=ctx.goals[0].id, answer=declaration.answer, source_call_ids=declaration.source_call_ids)]})
            branches = [b for b in ctx.available_branches if b[1] in available]
            if ctx.prior_review is not None:
                declaration = declaration.model_copy(update={"goal_results": [*ctx.prior_review.goal_results,
                    *(row for row in declaration.goal_results if row.goal_id not in ctx.carried_ids)]})
            rejected_composition = [row for row in declaration.goal_results
                if row.goal_id in ctx.composition_ids and row.status != "completed"
                and row.review_note.strip()]
            if ctx.valid_compositions and rejected_composition and not ctx.review_retry:
                feedback = "\n".join(f"{row.goal_id}: {row.review_note}" for row in rejected_composition)
                if correction := await dispatch_composition(ctx, feedback):
                    return correction
            answer, statuses = finish_goals(ctx, ctx.goals, declaration, branches)
            if ctx.pending_coordination and any(row.status == "gap" and row.goal_id not in ctx.completed_goal_ids for row in statuses):
                correction = await retry_coordination(ctx, ctx.message, "缺少的依赖目标仍可沿原授权完成，请先修正协调方式。")
                if correction is not None:
                    return correction
                await fail_final_response(ctx)
            followup = declaration.lookup_followup
            if followup is not None and ctx.lookup_review and not ctx.review_retry and ctx.action_available:
                gid = followup.goal_id
                row = next((item for item in statuses if item.goal_id == gid), None)
                goal = next((item for item in ctx.goals if item.id == gid), None)
                declared_gap = any(item.goal_id == gid and item.status in {"gap", "partial"}
                                   for item in declaration.goal_results)
                if (row is not None and goal is not None and row.status in {"gap", "partial"} and declared_gap
                        and gid in ctx.receipts.searched_standard and gid not in ctx.carried_ids and not _document_goal_kind(goal)):
                    revision = canonical_json_hash(sorted({
                        canonical_json_hash(source["reference"])
                        for goal_id, key, node, _ in branches if goal_id == gid and key in row.source_call_ids
                        for source in ctx.receipts.clause_sources.get((key, node), ())
                        if isinstance(source.get("reference"), dict)
                    }))
                    query = " ".join(followup.query.split()).casefold()
                    repeated = any(item["goal_id"] == gid and item["source"] == followup.source
                                   and (item["query"] == query or item["revision"] == revision)
                                   for item in ctx.lookup_history)
                    web_allowed = (followup.source == "web" and not ctx.local_only and ctx.lead.web_search_enabled
                                   and ctx.lead.standard_web_available and gid not in ctx.standard_web_goals
                                   and ctx.lead.research_run is not None and ctx.lead.research_run.can_continue_work())
                    action = None if repeated else _lookup_followup_action(goal, followup, goals=ctx.goals,
                        local_searches=ctx.receipts.local_standard_tools.get(gid, set()), web_allowed=web_allowed,
                        supplements=ctx.active_inputs[1:], supplement_owners=ctx.supplement_owners)
                    if action is not None and len(action["task"]) <= 12000:
                        completed_ids = {item.goal_id for item in statuses if item.status == "completed"}
                        return ModelResponse(result=[AIMessage(content="", id=ctx.message.id, usage_metadata=ctx.message.usage_metadata,
                            tool_calls=[{"name": "ndt_action", "id": uuid4().hex, "args": {"action": action}}],
                            additional_kwargs={"ndt_delivery_validated": True, "ndt_dispatch_scope": ctx.scope_key,
                                "ndt_lookup_followup": {"goal_id": gid, "source": followup.source, "query": query,
                                    "revision": revision, "completed": [item.model_dump() for item in declaration.goal_results
                                                                         if item.goal_id in completed_ids]},
                                **({"ndt_standard_web_goal": gid} if followup.source == "web" else {})})])
                    row.answer = "\n\n".join(dict.fromkeys(filter(None, (row.answer, f"仍待核验：{followup.gap}"))))
                    answer = "\n\n".join(dict.fromkeys(item.answer for item in statuses))
            if ctx.receipts.failed_public_jobs and not ctx.dispatch_feedback and ctx.action_available and can_retry_review(ctx):
                attempted = {gid for key in ctx.bound_calls if key in ctx.delegated_calls
                             for action in [ctx.delegated_calls[key]["args"]["action"]]
                             for order in (action.get("nodes") or [action]) for gid in order.get("user_goal_ids", [])}
                untouched = [row.goal_id for row in statuses if row.status == "gap"
                             and row.goal_id in ctx.public_goals and row.goal_id not in attempted]
                if untouched:
                    return ctx.retry("dispatch", ctx.message, "仍有可执行的独立目标尚未派工。请使用这些目标的检索约束和备用来源："
                        + json.dumps({gid: ctx.public_goals[gid] for gid in untouched}, ensure_ascii=False))
            explicitly_rejected = {row.goal_id for row in declaration.goal_results if row.status == "gap"}
            explicitly_rejected.update(ctx.receipts.document_gaps)
            explicitly_rejected.update(ctx.receipts.reviewed_web_gaps)
            reviewable = {gid for gid, _, _, _ in branches} - explicitly_rejected
            if len(ctx.goals) > 1 and any(row.status == "gap" and row.goal_id in reviewable for row in statuses):
                settled_ids = {row.goal_id for row in statuses if row.status != "gap" or row.goal_id in explicitly_rejected}
                settled = [row for row in declaration.goal_results if row.goal_id in settled_ids]
                if settled and can_retry_review(ctx):
                    return retry_review(ctx, ctx.message, FinalDeliveryVerdict(kind=declaration.kind, goal_results=settled))
                if all(row.status == "gap" for row in statuses):
                    raise ValueError("The review omitted the usable receipts")
            if (len(ctx.goals) == 1 and statuses[0].status == "gap" and statuses[0].answer != _VERSION_GAP and not ctx.targets
                    and ctx.goals[0].id not in explicitly_rejected):
                raise ValueError("The review has no accepted receipt for this goal")
            return await reviewed_reply(ctx, ctx.message, declaration.kind, answer, statuses, submission=declaration)
        except (ValueError, ValidationError) as exc:
            if ctx.control is not None and ctx.task_contract is not None:
                issue = "复核字段格式不正确。" if isinstance(exc, ValidationError) else str(exc)[:1200]
                with ctx.control.state_lock:
                    ctx.control.state.setdefault("coordination_audit", []).append({"kind": "review_rejected", "reason": issue,
                        "call_id": ctx.message.tool_calls[0].get("id") if ctx.message.tool_calls else None})
                await ctx.control.persist()
                ctx.message = ctx.message.model_copy(update={"additional_kwargs": {
                    **ctx.message.additional_kwargs, "ndt_result_review_issue": issue}})
            ctx.invalid_submission = isinstance(exc, ValidationError)
            ctx.message = ctx.message.model_copy(update={"tool_calls": [], "invalid_tool_calls": []})


async def finish_delivery(ctx):
    if (ctx.structured_delivery and ctx.available_branches and ctx.request.tool_choice != "research_review"
            and (ctx.lookup_review or ctx.ordinary_draft_review or ctx.resumed_plan_completed or ctx.receipts.result_references or len(ctx.goals) > 1
                 or ctx.invalid_submission and not ctx.formal_draft and not ctx.targets)):
        if ctx.pending_coordination:
            correction = await retry_coordination(ctx, ctx.message, "当前提案未完成剩余依赖目标的协调，不能直接转为最终答复。")
            if correction is not None:
                return correction
            await fail_final_response(ctx)
        if can_retry_review(ctx):
            return retry_review(ctx, ctx.message)
        if ctx.prior_review is not None:
            branches = [b for b in ctx.available_branches if ctx.prior_review.kind != "formal_document" or b[1] in ctx.receipts.formal_calls]
            answer, statuses = finish_goals(ctx, ctx.goals, ctx.prior_review, branches)
            if any(row.status != "gap" for row in statuses):
                return await reviewed_reply(ctx, ctx.message, ctx.prior_review.kind, answer, statuses)
        if getattr(ctx.lead.operations, "preview_only", False) is not True:
            await fail_final_response(ctx)
    if len(ctx.goals) > 1 and not ctx.ask_first and (ctx.delegated_calls or ctx.corrected or not ctx.action_available):
        answer, rows = finish_goals(ctx, ctx.goals, FinalDeliveryVerdict(kind="professional"), ctx.available_branches)
        if isinstance(ctx.lead.operations, NdtTools) and ctx.lead.operations.preview_only:
            return await reviewed_reply(ctx, ctx.message, "professional", answer, rows)
        if ctx.quality_goals:
            apply_quality(ctx, rows)
            answer = "\n\n".join(dict.fromkeys(row.answer for row in rows))
        return ModelResponse(result=[AIMessage(content=answer, id=ctx.message.id, usage_metadata=ctx.message.usage_metadata, additional_kwargs={"ndt_delivery": {
            "kind": "professional", "engineering_approval": False,
            "source_call_ids": list(dict.fromkeys(key for row in rows for key in row.source_call_ids)),
            "goals": goal_records(ctx, rows)}})])
    if (len(ctx.goals) == 1 and not ctx.eligible_calls and (ctx.goals[0].id in ctx.receipts.document_gaps or ctx.goals[0].id in ctx.receipts.plan_gaps
            or ctx.goals[0].id in ctx.receipts.reviewed_web_gaps and not ctx.receipts.unsettled_goals and not ctx.formal_draft)):
        answer, rows = finish_goals(ctx, ctx.goals, FinalDeliveryVerdict(kind="professional"), ctx.available_branches)
        return await reviewed_reply(ctx, ctx.message, "professional", answer, rows)
    if ctx.eligible_calls and getattr(ctx.lead.operations, "preview_only", False) is not True:
        await fail_final_response(ctx)
    if not ctx.delegated_calls and not ctx.corrected and ctx.action_available and not ctx.receipts.blockers:
        # Keep the rejected answer out of the stream. A graph jump charges the normal
        # model budget and rechecks cancellation, approvals and evidence on the next call.
        return ctx.retry("dispatch", ctx.message)
    safe = AIMessage(
        content=("正文预览的交付引用尚未通过核验，已保留读取记录；请重新生成预览。"
                 if getattr(ctx.lead.operations, "preview_only", False) is True else
                 _DELEGATION_UNAVAILABLE if ctx.formal_draft else
                 "\n\n".join(dict.fromkeys(ctx.receipts.blockers)).strip() if ctx.receipts.blockers else _LOOKUP_UNAVAILABLE),
        id=ctx.message.id,
        usage_metadata=ctx.message.usage_metadata,
        response_metadata=ctx.message.response_metadata,
        additional_kwargs={"delegation_delivery_gated": True, "ndt_delivery_failed": not ctx.receipts.blockers},
    )
    return ModelResponse(result=[safe], structured_response=ctx.response.structured_response)

async def delivery_node(state, runtime: Runtime[TurnContext]):
    await prepare_submission(runtime.context)
    return {"ndt_stage": "delivery"}


class DirectText(AsyncCallbackHandler):
    """Publish only complete, checked sentences from this tool-free invocation."""

    run_inline = True

    def __init__(self, guard, turn):
        self.publish = guard.get("publish_text")
        self.id = canonical_json_hash(["ndt_direct", turn])
        self.text = ""
        self.sent = guard.get("sent", {}).get(self.id, "")
        self.blocked = False

    async def on_llm_new_token(self, token, *, chunk=None, **kwargs):
        message = getattr(chunk, "message", None)
        if not self.publish or self.blocked or message is None:
            return
        if message.tool_call_chunks or message.invalid_tool_calls:
            self.blocked = True
            return
        if not message.text:
            return
        self.text += message.text
        if len(self.text) > 4000:
            self.blocked = True
            return
        end = 1 + max(self.text.rfind(mark) for mark in "。！？!?\n")
        if end <= len(self.sent) or not self.text[:end].strip():
            return
        complete = self.text[:end]
        if not complete.startswith(self.sent) or not allowed_text(complete):
            self.blocked = True
            return
        await self.publish(self.id, complete[len(self.sent):])
        self.sent = complete


async def direct_answer_node(state, runtime: Runtime[TurnContext]):
    ctx = runtime.context
    if ctx.direct:
        goal, answer = ctx.direct
        message_id = ctx.message.id
    else:
        stream = DirectText(ctx.stream_guard, ctx.user_turn_id)
        message_id = stream.id
        try:
            check_direct_answer(ctx, ctx.goals)
            if locked_tool(ctx.request) or ctx.request.tool_choice or ctx.lead.legacy:
                raise ValueError("This step already has a tool lock")
        except ValueError:
            ctx.reply = ServerResponse(result=[AIMessage(content="当前目标需要重新核验，请重新提交请求。",
                                                       additional_kwargs={"ndt_delivery_failed": True})])
            return {"ndt_stage": "done"}
        goal = ctx.goals[0]
        ctx.stream_direct = callable(stream.publish)
        request = select_tools(ctx.request, tools=[], tool_choice=None, messages=[ctx.request.messages[ctx.user_index],
            HumanMessage(name="direct_answer", content="已核对本轮只需普通问答。直接用纯文本回答，不调用工具，不声明操作结果或专业结论。")])
        if ctx.stream_direct:
            request = request.override(model=request.model.with_config(callbacks=[stream]))
        result = await ctx.invoke(request)
        if isinstance(result, ServerResponse):
            ctx.reply = result
            return {"ndt_stage": "done"}
        ctx.message = result.result[-1]
        answer = ctx.message.text
        if (stream.blocked or ctx.message.tool_calls or ctx.message.invalid_tool_calls
                or not answer.startswith(stream.sent) or not allowed_text(answer)):
            ctx.reply = ModelResponse(result=[AIMessage(content=stream.sent + "本轮答复未通过核验。", id=message_id,
                usage_metadata=ctx.message.usage_metadata, additional_kwargs={"ndt_delivery_failed": True, "delegation_delivery_gated": True})])
            return {"ndt_stage": "done"}
    record = {"goal_id": goal.id, "task": goal.text, "status": "completed", "answer": answer,
              "source_call_ids": [], "web": False}
    ctx.reply = ModelResponse(result=[AIMessage(content=answer, id=message_id, usage_metadata=ctx.message.usage_metadata,
        additional_kwargs={"ndt_delivery": {"kind": "general", "goals": [record], "source_call_ids": [], "engineering_approval": False}})])
    return {"ndt_stage": "delivery"}
