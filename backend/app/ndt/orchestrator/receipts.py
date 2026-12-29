import json
from functools import partial

from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import ValidationError

from app.ndt.analysis_requirements import analysis_input_requirements
from app.ndt.delegation import delegation_effect_unknown, delegation_rejection, executable_plan_call, read_only_handoff
from app.ndt.delivery_goals import assigned_goals, final_summary_goal, plan_worker_task
from app.ndt.document_acceptance import DOCUMENT_BLOCK as _DOCUMENT_BLOCK
from app.ndt.document_previews import DocumentPreviewSources
from app.ndt.expert_handoff import ExpertHandoff, verify_review_coverage
from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.access_sop import STANDARD_READ_OPERATIONS, STANDARD_SEARCH_OPERATIONS
from app.ndt.kb.retrieval import normalize_number
from app.ndt.message_inspect import _public_standards_replies
from app.ndt.orchestrator.documents import _document_goal_kind, _ordinary_draft_body
from app.ndt.orchestrator.inputs import _NUMBER_DASHES, _STANDARD_NUMBER, _observed_lookup
from app.ndt.orchestrator.plans import _pending_plan_inputs
from app.ndt.planning import PlanConflictError, PlanNotFoundError
from app.ndt.repositories import content_hash
from app.ndt.roles import READ_ONLY_OPERATIONS
from app.ndt.services import NdtNotFoundError
from app.ndt.tools import NdtTools
from app.ndt.web_access import WEB_SEARCH_DISABLED_NOTICE


async def prepare_evidence(ctx):
    ctx.pages, ctx.seen_pages = {}, {}
    if ctx.check_clause_sources:
        for reply in ctx.turn:
            if isinstance(reply, ToolMessage) and reply.name == "read_knowledge_handoff" and reply.status != "error":
                try:
                    page = json.loads(reply.content)
                    key = (page["handoff_id"], page["manifest_sha256"])
                    ctx.pages.setdefault(key, []).extend(page["sources"])
                    ctx.seen_pages.setdefault(key, set()).add(page["page"])
                except (ValueError, TypeError, KeyError):
                    continue
    ctx.observed_lookup = partial(_observed_lookup, standard=ctx.standard, pages=ctx.pages,
        clauses=ctx.targets, numbers=ctx.standard_numbers if ctx.standard else set())

    ctx.corrected = bool(ctx.retry_counts.get("dispatch"))
    if ctx.current_fact and not ctx.lead.web_search_enabled and not ctx.ask_first:
        return ModelResponse(result=[AIMessage(content=WEB_SEARCH_DISABLED_NOTICE, additional_kwargs={"web_search_disabled": True})])
    context = getattr(ctx.request.runtime, "context", None)
    delivery_guard = context.get("__research_stream_guard") if isinstance(context, dict) else None
    if isinstance(delivery_guard, dict):
        # Provider callbacks precede validation, including the local preparation step.
        delivery_guard.update(suppress=True, redact_response=True)
    # Older checkpoints can contain a direct lookup by the lead. Its rows
    # are not a worker handoff, even if that historical lookup succeeded.
    if (ctx.lead.operations is not None and _public_standards_replies(ctx.request.messages)
            and not any(t.name == "ndt_action" for t in ctx.request.tools)):
        return ModelResponse(result=[AIMessage(content="已有检索记录尚未经过子任务交付和主审，本轮没有可交付的条款结论。",
            additional_kwargs={"delegation_delivery_gated": True, "ndt_delivery_failed": True})])
    ctx.target_kind = {"方案": "plan", "报告": "report"}.get(ctx.document_kind)
    from app.ndt.research import goal_review_questions
    ctx.review_questions = goal_review_questions(ctx.goals)
    ctx.public_goals = {g.id: ctx.review_questions[g.id] for g in ctx.goals if g.web or g.id in ctx.standard_web_goals}
    ctx.shared_review = sum(g.web for g in ctx.goals) > 1 and ctx.lead.web_search_enabled
    ctx.summary_goal = final_summary_goal(ctx.goals) if ctx.coordination_version == 1 else None
    # Only plans compiled at intake carry both the server's goal mark and
    # its scoped action. Manually planned or adopted work keeps its own review.
    ctx.intake_calls = set(ctx.intake_ids) & ctx.bound_calls if ctx.summary_goal else set()
    # Outer research middleware can redact a tool response before the model
    # sees it. Authenticate the original graph message in that case.
    ctx.original_messages = {message.id: message for message in (ctx.request.state or {}).get("messages", [])
                         if isinstance(message, ToolMessage) and message.id}


def observed_standard_goal(ctx, value, goal, branch_key=None):
    if ctx.candidate_group and goal.id in ctx.candidate_group.ids:
        if goal.id == ctx.candidate_group.catalog_id:
            return branch_key in ctx.receipts.completed_candidate_catalogs
        return bool(ctx.candidate_group.clause.sources(ctx.receipts.clause_sources.get(branch_key, ())))
    clauses = ctx.goal_clauses.get(goal.id, ())
    numbers = ctx.standard_numbers if len(ctx.goals) == 1 else {
        normalize_number(code.translate(_NUMBER_DASHES)) for code in _STANDARD_NUMBER.findall(goal.text)
        if any(c.isdigit() for c in code)
    }
    return _observed_lookup(value, standard=True, clauses=clauses, numbers=numbers, pages=ctx.pages)


async def read_receipts(ctx):
    for ctx.tool_message in ctx.turn:
        if not isinstance(ctx.tool_message, ToolMessage) or ctx.tool_message.name != "ndt_action" or ctx.tool_message.tool_call_id not in ctx.delegated_calls:
            continue
        call = ctx.delegated_calls[ctx.tool_message.tool_call_id]
        original = ctx.original_messages.get(ctx.tool_message.id, ctx.tool_message)
        if original.tool_call_id != ctx.tool_message.tool_call_id or not await ctx.lead._trusted_handoff(ctx.request.messages[ctx.user_index], call, original):
            continue
        try:
            ctx.tool_result = json.loads(original.content)
        except (TypeError, ValueError):
            continue
        if not isinstance(ctx.tool_result, dict):
            continue
        ctx.data = ctx.tool_result.get("data") if isinstance(ctx.tool_result.get("data"), dict) else {}
        ctx.action = call["args"]["action"]
        ctx.operation = ctx.action["operation"]
        if ctx.operation == "plan":
            if not executable_plan_call(ctx.action):
                plan_id, ctx.node_id = ctx.action.get("inspect_plan_id"), ctx.action.get("inspect_node_id")
                offset, revision = ctx.action.get("inspect_offset", 0), ctx.action.get("expected_revision")
                takeover = ctx.takeovers.get(ctx.tool_message.tool_call_id)
                if (ctx.explicit_pending and plan_id == ctx.data.get("plan_id") == ctx.pending and not ctx.node_id and takeover
                        and takeover["plan_id"] == plan_id and ctx.tool_result.get("state") == "succeeded"
                        and ctx.data.get("status") in {"blocked", "review_required"} and type(ctx.data.get("revision")) is int):
                    rows = ctx.data.get("nodes", ())
                    if not any(row.get("state") == "waiting_approval" or delegation_effect_unknown(row) for row in rows):
                        ctx.receipts.adopted_plans[plan_id] = takeover
                        ctx.receipts.plan_reviews[plan_id] = {"plan_id": plan_id, "revision": ctx.data["revision"], "nodes": {
                            row["node_id"]: {"node_id": row["node_id"], "reason": row.get("reason"), "answer_sha256": row["answer_sha256"]}
                            for row in rows if row.get("state") == "review_required" and isinstance(row.get("answer_sha256"), str)}}
                if (isinstance(plan_id, str) and (review := ctx.receipts.plan_reviews.get(plan_id)) and isinstance(ctx.node_id, str)
                        and type(offset) is int and (revision is None or type(revision) is int)):
                    ctx.receipts.attempted_plan_inspects.add((plan_id, ctx.node_id, offset, revision if revision is not None else review["revision"]))
                node = ctx.data.get("selected_node") or {}
                page = node.get("delivery_page") or {}
                node_result = node.get("result") or {}
                ctx.node_id = (node.get("definition") or {}).get("node_id")
                if (ctx.tool_result.get("state") == "succeeded" and ctx.data.get("plan_id") == ctx.action.get("inspect_plan_id")
                        and ctx.node_id == node_result.get("node_id") == ctx.action.get("inspect_node_id") and ctx.node_id):
                    if page.get("complete_text_read"):
                        ctx.receipts.inspected_nodes[(ctx.data["plan_id"], ctx.node_id)] = page["answer_sha256"]
                    if (type(ctx.data.get("revision")) is int and (review := ctx.receipts.plan_reviews.get(ctx.data["plan_id"]))
                            and (row := review["nodes"].get(ctx.node_id))
                            and page.get("answer_sha256") == row["answer_sha256"]):
                        review["revision"] = ctx.data["revision"]
                        row["next_offset"] = page.get("next_offset")
                        page_key = ctx.data["plan_id"], ctx.node_id, row["answer_sha256"]
                        prior = ctx.receipts.plan_review_text.get(page_key, "") if page.get("offset") else ""
                        text = (node_result.get("data") or {}).get("answer")
                        if isinstance(text, str) and page.get("offset") == len(prior):
                            ctx.receipts.plan_review_text[page_key] = prior + text
                            row["complete_text_read"] = (bool(page.get("complete_text_read")) and page.get("next_offset") is None
                                and content_hash(ctx.receipts.plan_review_text[page_key]) == row["answer_sha256"])
                            definition = node.get("definition") or {}
                            definition_task = definition.get("task", "")
                            if (ctx.data["plan_id"] in ctx.receipts.summary_plans and ctx.node_id == ctx.summary_goal.id
                                    and definition_task and definition_task == ctx.receipts.plans_in_turn[ctx.data["plan_id"]].get(ctx.node_id, {}).get("task")):
                                # The execution suffix teaches the worker how to fetch pages.
                                # Review the actual assignment against its declared dependencies.
                                row["task"] = definition_task
                                row["depends_on"] = list(ctx.summary_goal.depends_on)
                            else:
                                row["task"] = plan_worker_task(node_result.get("execution_task") or definition_task,
                                                               definition_task, definition.get("worker_step_offset"))
                continue
            if (ctx.action.get("reviewed_nodes") and isinstance(ctx.action.get("resume_plan_id"), str)
                    and (ctx.tool_message.tool_call_id in ctx.takeovers or ctx.action["resume_plan_id"] in ctx.receipts.summary_plans)
                    and type(ctx.action.get("expected_revision")) is int):
                ctx.receipts.attempted_plan_reviews.add((ctx.action.get("resume_plan_id"), ctx.action.get("expected_revision")))
            if ctx.data.get("plan_id") and ctx.tool_message.tool_call_id in ctx.bound_calls and (ctx.action.get("nodes") or ctx.tool_message.tool_call_id in ctx.takeovers):
                ctx.receipts.plans_in_turn.setdefault(ctx.data["plan_id"], {node["node_id"]: node for node in ctx.action.get("nodes", ())})
                if ctx.tool_message.tool_call_id in ctx.intake_calls and ctx.action.get("nodes"):
                    ctx.receipts.summary_plans.add(ctx.data["plan_id"])
                if (binding := ctx.takeovers.get(ctx.tool_message.tool_call_id)) and binding["plan_id"] == ctx.data["plan_id"]:
                    ctx.receipts.adopted_plans[ctx.data["plan_id"]] = binding
            if (ctx.action.get("resume_plan_id") and ctx.data.get("status") == "completed"
                    and not (ctx.data.get("resumed_nodes") or ctx.data.get("reviewed_nodes"))):
                continue
            if (ctx.tool_result.get("state") == "succeeded" and ctx.data.get("status") == "completed" and type(ctx.data.get("revision")) is int
                    and (takeover := ctx.takeovers.get(ctx.tool_message.tool_call_id))
                    and ctx.data.get("plan_id") == takeover["plan_id"] == ctx.action.get("resume_plan_id")):
                ctx.receipts.resumed_plan_completions[ctx.tool_message.tool_call_id] = (ctx.data["plan_id"], ctx.data["revision"])
        ctx.receipts.trusted_calls.add(ctx.tool_message.tool_call_id)
        if ctx.operation != "plan" and isinstance(ctx.data.get("result_ref"), dict):
            ctx.receipts.result_references[ctx.tool_message.tool_call_id] = ctx.data["result_ref"]
        if ctx.tool_message.tool_call_id in ctx.composition_marks:
            descriptor = ctx.composition_marks[ctx.tool_message.tool_call_id]
            phase = (ctx.data.get("delegation_receipt") or {}).get("delegation_id")
            child = ctx.control.state.get("children", {}).get(phase, {}) if ctx.control else {}
            try:
                if child.get("public_composition") != descriptor or canonical_json_hash(ctx.action) != descriptor["action_sha256"]:
                    raise PermissionError("Composition receipt is not bound to its original worker")
                ctx.valid_compositions[ctx.tool_message.tool_call_id] = ctx.lead.research_run.validate_composition(ctx.task_contract, descriptor)
            except (PermissionError, KeyError):
                ctx.receipts.result_references.pop(ctx.tool_message.tool_call_id, None)
                continue
        branches = [(None, ctx.data, ctx.tool_result)]
        ctx.plan_blocked = False
        ctx.pending_plan_questions = None
        ctx.review_states = []
        if ctx.operation == "plan":
            if (ctx.tool_message.tool_call_id in ctx.bound_calls and any(node.get("report_source") for node in ctx.action.get("nodes", ()))
                    and (ctx.data.get("status") in {"failed", "blocked"} or ctx.tool_result.get("state") in {"failed", "blocked"})):
                ctx.receipts.pinned_report_plan_failed = True
            branches = [(node.get("node_id"), node.get("data") or {}, node) for node in ctx.data.get("nodes", [])]
            ctx.plan_blocked = any(node.get("state") == "waiting_approval" or delegation_effect_unknown(node)
                               for _, _, node in branches)
            if (ctx.tool_message.tool_call_id in ctx.bound_calls and isinstance(ctx.data.get("plan_id"), str)
                    and type(ctx.data.get("revision")) is int):
                # A later result for the same plan replaces questions from an earlier revision.
                ctx.receipts.plan_questions[ctx.data["plan_id"]] = []
                ctx.receipts.plan_input_review_candidates.pop(ctx.data["plan_id"], None)
                ctx.receipts.plan_reviews.pop(ctx.data["plan_id"], None)
                if not ctx.plan_blocked and ctx.data.get("status") in {"blocked", "review_required"}:
                    if "coordination_version" in ctx.data:
                        if type(ctx.data["coordination_version"]) is int and ctx.data["coordination_version"] == 1:
                            ctx.receipts.plan_questions[ctx.data["plan_id"]] = [{**item, "coordination_version": 1}
                                for item in ctx.data.get("input_questions", ()) if isinstance(item, dict)]
                            ctx.receipts.plan_input_review_candidates[ctx.data["plan_id"]] = {"plan_id": ctx.data["plan_id"],
                                "revision": ctx.data["revision"], "nodes": []}
                    else:
                        ctx.pending_plan_questions = ctx.receipts.plan_questions[ctx.data["plan_id"]]
                if not ctx.plan_blocked:
                    waiting = {node_id: {"node_id": node_id, "reason": wrapper.get("reason"),
                                         "answer_sha256": wrapper["answer_sha256"]}
                               for node_id, _, wrapper in branches if isinstance(node_id, str)
                               and wrapper.get("state") == "review_required" and isinstance(wrapper.get("answer_sha256"), str)}
                    if waiting:
                        ctx.receipts.plan_reviews[ctx.data["plan_id"]] = {"plan_id": ctx.data["plan_id"], "revision": ctx.data["revision"], "nodes": waiting}
        for ctx.node_id, ctx.value, ctx.wrapper in branches:
            await read_branch(ctx)
        research = ctx.data.get("research") or {}
        receipt = ctx.data.get("delegation_receipt") or {}
        diagnostic_only = ctx.review_states == ["diagnostic"]
        if ctx.operation != "plan" and diagnostic_only and not any(item.get("state") == "succeeded" for item in receipt.get("actions", [])):
            continue
        all_web_reviewed = bool(ctx.review_states) and all(status == "complete" for status in ctx.review_states)
        goal_matched = any(row[1] == ctx.tool_message.tool_call_id for row in ctx.receipts.goal_branches)
        if ctx.operation == "plan" and goal_matched and not ctx.plan_blocked:
            ctx.receipts.plan_calls_with_results.add(ctx.tool_message.tool_call_id)
        if ctx.review_states and len(ctx.review_states) == len(branches) and all(status == "partial" for status in ctx.review_states):
            ctx.receipts.partial_only_calls.add(ctx.tool_message.tool_call_id)
        if ctx.operation != "plan" and all_web_reviewed and goal_matched:
            ctx.receipts.reviewed_research_calls.add(ctx.tool_message.tool_call_id)
        if ctx.tool_result.get("state") != "succeeded":
            continue
        if not goal_matched:
            continue
        if (ctx.operation == "plan" and ctx.data.get("status") == "completed" and ctx.data.get("nodes")
                and (not ctx.current_fact or all_web_reviewed)
                and (not ctx.explicit_lookup or all_web_reviewed or goal_matched
                     or any(ctx.observed_lookup(node.get("data") or {}) for node in ctx.data["nodes"]))
                and all(node.get("state") == "completed" and not delegation_effect_unknown(node)
                        for node in ctx.data["nodes"])):
            ctx.receipts.completed_calls.add(ctx.tool_message.tool_call_id)
            if ctx.receipts.document_kinds.get(ctx.tool_message.tool_call_id) or (ctx.document_kind and not ctx.target_kind and any(
                    ctx.document_kind in ((node.get("data") or {}).get("answer") or "") for node in ctx.data["nodes"])):
                ctx.receipts.formal_calls.add(ctx.tool_message.tool_call_id)
        elif (ctx.operation != "plan" and ctx.data.get("execution_status") == "completed"
              and isinstance(ctx.data.get("answer"), str) and ctx.data["answer"].strip()
              and receipt.get("schema_version") == "ndt-delegation-receipt-v1"
              and not delegation_rejection(ctx.data, receipt)
              and (not ctx.current_fact or ctx.tool_message.tool_call_id in ctx.receipts.reviewed_research_calls or ctx.tool_message.tool_call_id in ctx.valid_compositions)
              and (not ctx.explicit_lookup or ctx.observed_lookup(ctx.data) or ctx.tool_message.tool_call_id in ctx.receipts.reviewed_research_calls
                   or goal_matched)
              and (not research or ctx.tool_message.tool_call_id in ctx.receipts.reviewed_research_calls or diagnostic_only)):
            ctx.receipts.completed_calls.add(ctx.tool_message.tool_call_id)
            if ctx.receipts.document_kinds.get(ctx.tool_message.tool_call_id) or (ctx.document_kind and not ctx.target_kind and ctx.document_kind in (ctx.action.get("task") or "")):
                ctx.receipts.formal_calls.add(ctx.tool_message.tool_call_id)
                if (ctx.document_kind and not ctx.target_kind and ctx.operation == "delegate_temporary"
                        and ctx.tool_message.tool_call_id in ctx.bound_calls and not ctx.action.get("tools")
                        and (body := _ordinary_draft_body(ctx.data, receipt, ctx.document_kind))):
                    ctx.receipts.ordinary_drafts[ctx.tool_message.tool_call_id] = body


async def read_branch(ctx):
    ctx.branch_key = (ctx.tool_message.tool_call_id, ctx.node_id)
    ctx.requested_node = ctx.action
    if ctx.node_id:
        ctx.requested_node = next((n for n in ctx.action.get("nodes", []) if n.get("node_id") == ctx.node_id), {})
        if not ctx.requested_node and ctx.data.get("plan_id") == ctx.action.get("resume_plan_id"):
            ctx.requested_node = ctx.receipts.plans_in_turn.get(ctx.data.get("plan_id"), {}).get(ctx.node_id, {})
    ctx.assigned_task = ctx.wrapper.get("execution_task") or ctx.requested_node.get("task", "")
    ctx.bound = ctx.tool_message.tool_call_id in ctx.bound_calls and bool(ctx.requested_node)
    # Goal IDs belong to the original request. Reuse the original
    # turn-bound assignment, never a saved plan's local IDs alone.
    ctx.goal_ids = (ctx.requested_node.get("user_goal_ids", []) if ctx.bound else
                ctx.wrapper.get("user_goal_ids") or ctx.requested_node.get("user_goal_ids", []))
    takeover = ctx.takeovers.get(ctx.tool_message.tool_call_id)
    ctx.adopted = bool(takeover and ctx.tool_result.get("state") == "succeeded" and ctx.data.get("status") == "completed"
                   and ctx.data.get("plan_id") == takeover["plan_id"] == ctx.action.get("resume_plan_id")
                   and (ctx.node_id in (*ctx.data.get("resumed_nodes", []), *ctx.data.get("reviewed_nodes", []))
                        or ctx.wrapper.get("answer_sha256") and
                        ctx.receipts.inspected_nodes.get((ctx.data["plan_id"], ctx.node_id)) == ctx.wrapper["answer_sha256"]))
    if ctx.adopted:
        ctx.goal_ids, ctx.bound = [takeover["goal_id"]], True
    ctx.reference = ctx.value.get("research") or {}
    ctx.matched = assigned_goals(ctx.goals, ctx.assigned_task, web=bool(ctx.reference), declared=ctx.goal_ids, bound=ctx.bound)
    if (ctx.operation == "plan" and ctx.data.get("plan_id") in ctx.receipts.plan_input_review_candidates and ctx.node_id
            and (ctx.bound and ctx.matched or takeover and ctx.data["plan_id"] == takeover["plan_id"] == ctx.action.get("resume_plan_id"))):
        handoff = ctx.wrapper.get("handoff") or {}
        active_reviews = {question.get("review_id") for question in ctx.receipts.plan_questions[ctx.data["plan_id"]]}
        missing = [item.model_dump(mode="json") for item in _pending_plan_inputs(ctx.wrapper)
                   if item.gap_id and handoff.get("input_review_fields", {}).get(item.field) not in active_reviews]
        if missing:
            ctx.receipts.plan_input_review_candidates[ctx.data["plan_id"]]["nodes"].append({"node_id": ctx.node_id,
                "task": ctx.requested_node.get("task", ctx.assigned_task)[:7000], "user_goal_ids": ctx.goal_ids, "missing_inputs": missing})
    if (ctx.pending_plan_questions is not None and ctx.node_id and ctx.node_id in ctx.data.get("resumable_nodes", (ctx.node_id,))
            and (ctx.bound and ctx.matched or takeover and ctx.data["plan_id"] == takeover["plan_id"] == ctx.action.get("resume_plan_id"))):
        for item in _pending_plan_inputs(ctx.wrapper):
            ctx.pending_plan_questions.append({"plan_id": ctx.data["plan_id"], "revision": ctx.data["revision"],
                "node_id": ctx.node_id, "field": item.field, "question": item.question})
    if not ctx.matched:
        return
    if ctx.bound and ctx.wrapper.get("state") == "blocked":
        detail = {
            "document_acceptance_missing_body_or_rows": "方案或报告缺少可核验的正文或指定的受检对象行。",
            "document_acceptance_missing_matching_write": "没有找到与交付正文一致的保存版本。",
        }.get(ctx.wrapper.get("reason"))
        if detail:
            ctx.receipts.document_gaps.update((goal_id, detail) for goal_id in ctx.matched)
    if ctx.bound and ctx.node_id and ctx.wrapper.get("state") in {"blocked", "failed"}:
        reason = ctx.wrapper.get("reason") or ""
        detail = {
            "human_input_required": "本轮计划暂停在所需的输入或参数确认，后续节点尚未执行。",
            "verified_standard_evidence_required": "本轮计划缺少已核实的标准原文依据。",
            "plan_standard_evidence_missing": "本轮计划缺少已核实的标准原文依据。",
            "research_no_progress": "网页补查没有取得覆盖更多必答目标的原文依据，已保留已读资料与缺口。",
            "research_strategy_unavailable": "暂无可执行的网页补查策略，已保留已读资料与缺口。",
            "lead_budget_decision_required": "本轮研究节点需要先确定可用预算和下一步取证范围。",
        }.get(reason)
        if not detail and reason.startswith("required_operations_missing:"):
            detail = "本轮计划缺少必需操作的成功回执，后续节点尚未执行。"
        if detail:
            ctx.receipts.plan_gaps.update((goal_id, detail) for goal_id in ctx.matched)
    if ctx.node_id and ctx.wrapper.get("state") == "review_required" and ctx.data.get("plan_id") in ctx.receipts.plan_reviews:
        ctx.receipts.plan_gaps.update((goal_id, "计划已保留，需复核该节点的交付原文后继续。") for goal_id in ctx.matched)
    if ctx.plan_blocked or ctx.tool_result.get("state") == "waiting_approval" or delegation_effect_unknown(ctx.wrapper, ctx.value):
        ctx.receipts.unsettled_goals.update(ctx.matched)
    if ctx.value.get("knowledge_evidence") or ctx.value.get("research"):
        ctx.receipts.evidence_review_calls.add(ctx.tool_message.tool_call_id)
    ctx.branch_receipt = ctx.value.get("delegation_receipt") or ctx.wrapper.get("delegation_receipt") or {}
    if (ctx.coordination_version == 1 and ctx.bound and read_only_handoff(ctx.value, ctx.branch_receipt)
            and any(item.get("operation") in {"capabilities", "software_catalog"} and item.get("state") == "succeeded"
                    and (item.get("output_refs") or {}).get("analysis_available") is False
                    for item in ctx.branch_receipt.get("actions", ()))):
        for goal in ctx.goals:
            if goal.id in ctx.matched and (goal.output, goal.operation) == ("analysis", "compute"):
                ctx.receipts.capability_gaps[goal.id] = "当前环境没有可执行的分析能力，尚未取得这项分析的可核验结果。"
    if (ctx.coordination_version == 1 and ctx.bound and ctx.node_id is None and ctx.operation in {"delegate", "delegate_temporary"}
            and ctx.tool_result.get("state") == "succeeded" and ctx.value.get("stage_outcome") == "blocked"
            and not delegation_effect_unknown(ctx.wrapper, ctx.value)):
        info = ctx.control.state["children"].get(ctx.branch_receipt.get("delegation_id")) or {}
        report = info.get("stage_report") or {}
        if set(info.get("budget_goal_ids") or ()) == set(ctx.matched) and report.get("outcome") == "blocked":
            questions = tuple(dict.fromkeys(item["question"] for item in report.get("missing_inputs", ())
                if item.get("kind") == "user_input" and item.get("question")))
            if questions:
                ctx.receipts.direct_input_gaps.update((goal_id, questions) for goal_id in ctx.matched)
    if "expert_handoff" in ctx.value:
        try:
            handoff = ExpertHandoff.model_validate(ctx.value["expert_handoff"])
        except ValidationError:
            ctx.receipts.blockers.append("专家交接字段未通过核验。")
            return
        if (handoff.delegation_id != ctx.branch_receipt.get("delegation_id") or handoff.expert != ctx.branch_receipt.get("expert")
                or handoff.task_fingerprint != ctx.branch_receipt.get("task_fingerprint") or handoff.node_id != ctx.node_id
                or (ctx.bound and handoff.user_goal_ids and set(handoff.user_goal_ids) != set(ctx.goal_ids))):
            ctx.receipts.blockers.append("专家交接与原派工记录不匹配。")
            return
        if handoff.execution_status == "completed" and not delegation_effect_unknown(ctx.value, ctx.wrapper):
            handoff.quality_review = verify_review_coverage(handoff.quality_review, handoff.targets, ctx.branch_receipt.get("actions", []))
            for gid in ctx.matched:
                ctx.receipts.expert_handoffs[gid, *ctx.branch_key] = handoff
    ctx.actions = ctx.branch_receipt.get("actions", [])
    if ctx.bound and not ctx.requested_node.get("report_source") and not ctx.plan_blocked and ctx.value.get("execution_status") == "completed" and (
            ctx.branch_receipt.get("expert") == "ndt-report-writer"):
        for item in ctx.actions:
            if item.get("operation") == "published_results" and item.get("state") == "succeeded":
                ids = (item.get("output_refs") or {}).get("published_result_ids")
                if isinstance(ids, list):
                    ctx.receipts.report_source_reads.update((gid, bool(ids)) for gid in ctx.matched)
    for action_result in ctx.actions:
        refs = action_result.get("output_refs") or {}
        rejection = refs.get("document_rejection")
        if (action_result.get("state") == "failed" and refs.get("effect_status") == "not_started"
                and refs.get("deliverable_kind") == "plan" and isinstance(rejection, dict)
                and isinstance(detail := rejection.get("message"), str)):
            for goal_id in ctx.matched:
                goal = next(g for g in ctx.goals if g.id == goal_id)
                if _document_goal_kind(goal) == "plan":
                    ctx.receipts.document_gaps[goal_id] = detail[:1000]
    ctx.receipts.report_actions.extend(ctx.actions)
    if ctx.check_clause_sources:
        evidence = ctx.value.get("knowledge_evidence") or {}
        key = (evidence.get("handoff_id"), evidence.get("manifest_sha256"))
        if evidence.get("status") == "paged" and len(ctx.seen_pages.get(key, ())) < evidence.get("page_count", 0):
            ctx.receipts.pending_evidence = True
        if (ctx.node_id is None or ctx.wrapper.get("state") == "completed") and ctx.value.get("execution_status") == "completed":
            originals = evidence.get("sources") or ctx.pages.get(key, [])
            if ctx.candidate_group and set(ctx.matched).intersection(ctx.candidate_group.ids):
                from app.ndt.kb.search_results import complete_candidate_references

                references = (complete_candidate_references(ctx.branch_receipt, ctx.candidate_group)
                              if ctx.bound and ctx.candidate_group.permits(ctx.requested_node, ctx.matched) else set())
                if references:
                    ctx.receipts.completed_candidate_catalogs.add(ctx.branch_key)
                originals = [source for source in originals if canonical_json_hash(source.get("reference")) in references]
            ctx.receipts.clause_sources[ctx.branch_key] = originals
        successful = [item for item in ctx.actions if item.get("state") == "succeeded"]
        tool_results = ctx.branch_receipt.get("tool_results") or {}
        reads = ({item.get("operation") for item in successful} | set(tool_results.get("by_name", {}))
                 | set(tool_results.get("failed_by_name", {})))
        if (not ctx.plan_blocked and ctx.branch_receipt.get("schema_version") == "ndt-delegation-receipt-v1"
                and read_only_handoff(ctx.value, ctx.branch_receipt)
                and (reads & (STANDARD_SEARCH_OPERATIONS | STANDARD_READ_OPERATIONS) or ctx.value.get("standard_search_calls"))):
            ctx.receipts.searched_standard.update(ctx.matched)
            for gid in ctx.matched:
                ctx.receipts.local_standard_tools.setdefault(gid, set()).update(reads & STANDARD_SEARCH_OPERATIONS)
                if ctx.bound and ctx.branch_receipt.get("delegation_id"):
                    ctx.receipts.standard_search_phases.setdefault(gid, set()).add(ctx.branch_receipt["delegation_id"])
    read_web_evidence(ctx)
    await read_completed_branch(ctx)


def read_web_evidence(ctx):
    if ctx.reference:
        ctx.receipts.own_web_attempts.update(ctx.matched)
    standard_web = {ctx.standard_web_calls[ctx.tool_message.tool_call_id]} if ctx.tool_message.tool_call_id in ctx.standard_web_calls else set()
    web_goals = [g.id for g in ctx.goals if g.id in ctx.matched
                 and (g.id in standard_web or g.need in {"public_source", "expert", "unclassified"})]
    ctx.scoped_web = False
    ctx.web_status, ctx.web_summary = None, None
    if (ctx.value.get("budget_handoff") and ctx.branch_receipt.get("schema_version") == "ndt-delegation-receipt-v1"
            and ctx.branch_receipt.get("execution_status") == "completed" and ctx.value.get("stage_outcome") != "stopped"
            and not delegation_effect_unknown(ctx.wrapper, ctx.branch_receipt)):
        ctx.receipts.limited_jobs[ctx.tool_message.tool_call_id] = ctx.value["budget_handoff"]
    if (ctx.reference and not ctx.formal_draft and ctx.lead.research_run is not None and not ctx.plan_blocked
            and ctx.branch_receipt.get("schema_version") == "ndt-delegation-receipt-v1"
            and not delegation_effect_unknown(ctx.wrapper) and read_only_handoff(ctx.value, ctx.branch_receipt)):
        # A legacy or mixed worker can acquire web tools during its assignment.
        # Its authenticated turn-bound receipt must use the same goal review.
        if ctx.standard and ctx.bound:
            for g in ctx.goals:
                if (g.id in ctx.matched and not _document_goal_kind(g)
                        and (g.need == "standard" or g.id in ctx.receipts.searched_standard)):
                    standard_web.add(g.id)
                    ctx.public_goals[g.id] = ctx.review_questions[g.id]
        ctx.standard_web_goals.update(standard_web)
        web_goals = list(dict.fromkeys([*web_goals, *(gid for gid in ctx.matched if gid in standard_web)]))
        # A trusted assignment already owns its user goals, including
        # a single public question. Keep legacy unbound handling separate.
        ctx.scoped_web = (bool(standard_web) or ctx.shared_review or ctx.bound and ctx.lead.web_search_enabled) and set(ctx.matched) <= ctx.public_goals.keys()
        if isinstance(ctx.reference.get("research_id"), str):
            research_id = ctx.reference["research_id"]
            ctx.receipts.research_continuations.setdefault(research_id, ctx.matched)
            role = ctx.branch_receipt.get("role")
            if ctx.bound and ctx.branch_receipt.get("expert") == "temporary" and role and role == ctx.requested_node.get("role"):
                ctx.receipts.research_roles[research_id] = role
            if type(ctx.reference.get("batch")) is int:
                ctx.receipts.review_receipts.add((research_id, ctx.reference["batch"]))
        status, explanation = ctx.lead.research_run.reviewed_handoff(ctx.reference)
        ctx.web_status, ctx.web_summary = status, explanation
        ctx.review_states.append(status)
        if ctx.scoped_web:
            review_goals = {gid: ctx.public_goals[gid] for gid in ctx.matched} if standard_web else ctx.public_goals
            gaps = {}
            sources, facts = ctx.lead.research_run.goal_review_handoff(ctx.reference, ctx.scope_key if ctx.bound else None, review_goals,
                ctx.matched, standard_lookup=bool(standard_web), reviewed_gaps=gaps)
            if facts:
                ctx.receipts.composition_sources[ctx.branch_key] = {
                    "research_id": ctx.reference["research_id"], "batch": ctx.reference["batch"],
                    "assigned_goal_ids": list(ctx.matched)}
            if sources:
                ctx.receipts.review_pages[ctx.reference["research_id"]] = (ctx.reference["batch"], sources)
            if ctx.node_id is None or ctx.data.get("status") == "completed":
                ctx.receipts.reviewed_web_gaps.update(gaps)
                for fact in facts:
                    gid = fact["goal_id"]
                    ctx.receipts.goal_evidence.setdefault((gid, *ctx.branch_key), []).append(fact)
                    ctx.receipts.research_by_goal_call.setdefault((gid, ctx.tool_message.tool_call_id), set()).add(ctx.reference["research_id"])
                    ctx.receipts.goal_branches.append((gid, *ctx.branch_key, fact["statement"]))
        if status == "diagnostic":
            ctx.receipts.blockers.append(explanation)
            for gid in web_goals:
                ctx.receipts.web_diagnostics[gid] = explanation
            if ctx.bound and set(ctx.matched) <= ctx.public_goals.keys():
                ctx.receipts.failed_public_jobs[ctx.reference["research_id"]] = (set(ctx.matched), ctx.assigned_task)
        elif status in {"complete", "partial"} and not ctx.scoped_web:
            for gid in web_goals:
                ctx.receipts.goal_branches.append((gid, *ctx.branch_key, explanation or ctx.value.get("answer") or ""))
            for gid in ctx.matched:
                ctx.receipts.research_by_goal_call.setdefault((gid, ctx.tool_message.tool_call_id), set()).add(ctx.reference["research_id"])
        if status == "partial" and not ctx.scoped_web:
            for gid in web_goals:
                ctx.receipts.partial_web_goals.setdefault(gid, {})[ctx.branch_key] = explanation
    elif ctx.reference:
        ctx.review_states.append(None)


async def read_completed_branch(ctx):
    if ((ctx.node_id is None or ctx.wrapper.get("state") == "completed") and ctx.value.get("execution_status") == "completed"
            and not delegation_rejection(ctx.value, ctx.value.get("delegation_receipt") or ctx.wrapper.get("delegation_receipt") or {})):
        original_text = (ctx.value.get("other_work_unreviewed") or {}).get("output") or ctx.value.get("answer") or ""
        if (ctx.node_id and ctx.data.get("status") == "completed" and ctx.value.get("answer_truncated")
                and ctx.value.get("delivery_ref") and ctx.lead.plan_store is not None
                and (ctx.formal_draft or ":::ndt-document" in original_text or ctx.summary_goal)):
            try:
                original_text = await ctx.lead.plan_store.completed_text(ctx.data["plan_id"], ctx.node_id, ctx.value["delivery_ref"])
            except (PlanConflictError, PlanNotFoundError, PermissionError, KeyError):
                original_text = ""
        if (original_text and not ctx.plan_blocked and (ctx.node_id or ctx.tool_result.get("state") == "succeeded")
                and ctx.branch_receipt.get("schema_version") == "ndt-delegation-receipt-v1"):
            if (ctx.summary_goal and ctx.node_id and ctx.bound and not ctx.adopted and ctx.goal_ids == [ctx.node_id]
                    and ctx.node_id in ctx.matched and read_only_handoff(ctx.value, ctx.branch_receipt)
                    and ctx.data.get("status") == "completed" and ctx.wrapper.get("worker") == "temporary"
                    and isinstance(original_text, str) and ctx.wrapper.get("answer_sha256") == content_hash(original_text)
                    and ctx.wrapper.get("answer_sha256") == (ctx.wrapper.get("lead_review") or {}).get("answer_sha256")
                    and (ctx.node_id != ctx.summary_goal.id or
                        set(ctx.requested_node.get("required_dependency_reads", ())) == set(ctx.summary_goal.depends_on))):
                ctx.receipts.reviewed_plan_bodies.setdefault(ctx.tool_message.tool_call_id, {})[ctx.node_id] = original_text
            if (ctx.bound and ctx.node_id is None and ctx.action.get("operation") == "delegate"
                    and ctx.branch_receipt.get("expert") == "ndt-data-analyst" and ctx.value.get("stage_outcome") == "complete"
                    and read_only_handoff(ctx.value, ctx.branch_receipt)
                    and (checklist := analysis_input_requirements(ctx.assigned_task)) and original_text == checklist.render()):
                ctx.receipts.analysis_checklists[ctx.tool_message.tool_call_id] = original_text
            for goal in ctx.goals:
                if goal.id not in ctx.matched:
                    continue
                if ctx.tool_message.tool_call_id in ctx.valid_compositions:
                    projection = ctx.valid_compositions[ctx.tool_message.tool_call_id]
                    facts = [f for f in projection["facts"] if f["goal_id"] == goal.id]
                    if facts:
                        ctx.receipts.goal_branches.append((goal.id, ctx.tool_message.tool_call_id, ctx.node_id, original_text))
                        ctx.receipts.goal_evidence[(goal.id, ctx.tool_message.tool_call_id, ctx.node_id)] = facts
                        ctx.receipts.research_by_goal_call[(goal.id, ctx.tool_message.tool_call_id)] = {f["research_id"] for f in facts}
                    continue
                if goal.web and (ctx.scoped_web or ctx.web_status not in {"complete", "partial"}):
                    continue
                if ctx.reference and ctx.web_status not in {"complete", "partial"}:
                    continue
                if goal.need == "unclassified" and ctx.explicit_lookup:
                    local_observed = observed_standard_goal(ctx, ctx.value, goal, ctx.branch_key) if ctx.standard else ctx.observed_lookup(ctx.value)
                    if not (ctx.adopted or ctx.web_status in {"complete", "partial"} or local_observed):
                        continue
                if goal.need == "project" and not ctx.adopted and not (any(a.get("state") == "succeeded" and
                        a.get("operation") in READ_ONLY_OPERATIONS | {"draft_create", "draft_update", "submit", "result_publish", "demo_calculate"} for a in ctx.actions)
                        or set(ctx.branch_receipt.get("tool_results", {}).get("by_name", {})) & {"read_conversation_file", "read_file"}):
                    continue
                if goal.need == "standard" and not observed_standard_goal(ctx, ctx.value, goal, ctx.branch_key):
                    continue
                if ctx.web_status == "partial":
                    ctx.receipts.partial_web_goals.setdefault(goal.id, {})[ctx.branch_key] = ctx.web_summary
                ctx.receipts.goal_branches.append((goal.id, ctx.tool_message.tool_call_id, ctx.node_id, (ctx.web_summary or ctx.value.get("answer")) if goal.web else original_text))
        for kind, body in _DOCUMENT_BLOCK.findall(original_text):
            if body.strip():
                ctx.receipts.documents.setdefault(ctx.branch_key, {}).setdefault(kind, set()).add(body.strip())
                ctx.receipts.document_kinds.setdefault(ctx.tool_message.tool_call_id, set()).add(kind)
                pinned_source = ctx.bound and bool(ctx.requested_node.get("report_source") or ctx.value.get("report_source_bound"))
                if (kind == "report" and (pinned_source or getattr(ctx.lead.operations, "preview_only", False) is True)
                        and ctx.value.get("expert") == "ndt-report-writer" and ctx.branch_receipt.get("delegation_id")):
                    selection = DocumentPreviewSources.model_validate(ctx.value.get("preview_sources", {}))
                    if pinned_source:
                        reads = [a for a in ctx.actions if a.get("state") == "succeeded" and a.get("operation") == "published_results"
                                 and a.get("action_id") and (a.get("output_refs") or {}).get("published_result_ids")]
                        if not reads:
                            continue
                        read = reads[-1]
                        ids = read["output_refs"]["published_result_ids"]
                        source_calls = list(dict.fromkeys([read["action_id"], *selection.source_action_ids]))[:32]
                        selection = selection.model_copy(update={"source_action_ids": source_calls, "published_result_ids": ids})
                    ctx.receipts.preview_branches.setdefault(body.strip(), []).append(
                        (ctx.branch_key, ctx.branch_receipt["delegation_id"], selection, ctx.actions, ctx.value.get("template_selection"))
                    )
        for item in ctx.actions:
            ref = item.get("output_refs") or {}
            if (item.get("state") == "succeeded" and item.get("operation") in {"draft_create", "draft_update", "draft_read"}
                    and ref.get("deliverable_id") and ref.get("version_id") and ref.get("deliverable_kind")):
                if item["operation"] != "draft_read" and not ref.get("content_hash") and isinstance(ctx.lead.operations, NdtTools):
                    try:
                        version = await ctx.lead.operations.datasets.projects.get_deliverable_version(ref["deliverable_id"], ref["version_id"])
                        if version.project_id == ctx.lead.operations.project_id:
                            ref = {**ref, "content_hash": version.content_hash}
                    except (NdtNotFoundError, PermissionError):
                        pass
                ctx.receipts.saved_documents.setdefault(ctx.branch_key, []).append((item["operation"], ref))
    if (ctx.standard and ctx.value.get("evidence_status") in {"no_local_evidence", "local_candidates_unverified", "local_read_unavailable"}
            and ctx.value.get("standard_search_calls")):
        ctx.receipts.blockers.append("本轮标准库检索未取得所问条款的可核验原文。请提供对应版本和条款页，以便核对。")
    if any(item.get("operation") in {"draft_create", "draft_update"}
           and item.get("output_refs", {}).get("deliverable_kind") in {None, "report"} for item in ctx.actions):
        ctx.receipts.report_calls.setdefault(ctx.tool_message.tool_call_id, set()).add(ctx.node_id)
        for gid in ctx.matched:
            ctx.receipts.report_goal_calls.setdefault(gid, set()).add(ctx.tool_message.tool_call_id)
