"""Consume verified ToolNode outputs once. Checkpoints contain references, never duplicate evidence bodies."""
import asyncio
import json
import re
from urllib.parse import quote as url_quote
from uuid import uuid4

from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import ValidationError

from app.ndt.delegation import delegation_effect_unknown, delegation_rejection, read_only_handoff
from app.ndt.delivery_goals import GoalResult, assigned_goals, ground_clauses, shared_goal_table, worker_scope
from app.ndt.expert_handoff import ExpertHandoff
from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.retrieval import standard_number_aliases
from app.ndt.model_call import ServerResponse, select_tools
from app.ndt.orchestrator.delivery import _completed_read_only_plan_answer, branch_value, delivery, failed, reviewed_reply
from app.ndt.orchestrator.intake import _PLAN_CLARIFICATION, _PLAN_REVIEW_PENDING, _pending_plan_inputs
from app.ndt.orchestrator.protocols import PlanSemanticReview, standard_observations, standard_web_order
from app.ndt.planning import PlanConflictError, PlanNotFoundError, plan_input_questions
from app.ndt.repositories import content_hash
from app.ndt.research import goal_review_questions
from app.ndt.roles import READ_ONLY_OPERATIONS
from app.ndt.tool_protocol import action_of, dispatch_call
from app.ndt.web_access import WEB_SEARCH_DISABLED_NOTICE
from deerflow.tools.ndt_protocol import LEAD_MESSAGES, NATIVE_MESSAGES

_NUMBER_DASHES = str.maketrans("－—–", "---")


def _observed_lookup(data, *, standard=False, clauses=(), numbers=(), pages=None):
    receipt = data.get("delegation_receipt") or {}
    if standard:
        evidence = data.get("knowledge_evidence") or {}
        if evidence.get("status") not in {"available", "paged"}:
            return False
        key = (evidence.get("handoff_id"), evidence.get("manifest_sha256"))
        sources = evidence.get("sources") or (pages or {}).get(key, [])
        standards = [
            source for source in sources
            if isinstance(source, dict) and isinstance(source.get("content"), str)
            and source["content"].strip() and source.get("kind") not in {"llm_wiki_summary", "wiki_summary"} and (
                (source.get("reference") or {}).get("schema_version") == "ndt-evidence-v1"
                or (source.get("metadata") or {}).get("standard_number")
            )
        ]
        if clauses:
            # Different delegations can supply different clauses of the same goal.
            return any(target.sources(standards) for target in clauses)
        if numbers:
            return any(numbers.intersection(standard_number_aliases(
                str(meta.get("standard_number") or "").translate(_NUMBER_DASHES), str(meta.get("edition") or "")
            )) for source in standards if (meta := source.get("metadata")))
        return bool(standards)
    controls = {*NATIVE_MESSAGES, "stage_progress", "research_progress", "ask_clarification", "write_file", "str_replace"}
    return (bool(data.get("knowledge_evidence"))
            or any(item.get("state") == "succeeded" and item.get("operation") in READ_ONLY_OPERATIONS
                   for item in receipt.get("actions", []))
            or bool(set(receipt.get("tool_results", {}).get("by_name", {})) - controls))


async def _confirmed_empty_standard_search(control, phases, goal, clauses):
    """Use the authenticated worker's exact, current search, not its free-form conclusion."""
    if not control or not phases or len(clauses) != 1:
        return False
    clause, = clauses
    if not all((clause.standard, clause.edition, clause.clause)):
        return False
    from app.ndt.kb.handoff import knowledge_search_key
    from app.ndt.kb.runtime import standard_search_revision

    scope = goal.constraints.get("library")
    if not scope:
        return False
    operation = f"search_{scope}_standards"
    with control.state_lock:
        rows = [row for phase in phases for row in control.state["children"].get(phase, {}).get("knowledge_queries", {}).values()
                if row.get("goal_id") == goal.id and row.get("operation") == operation]
    if not rows:
        return False
    targets = set()
    for standard in standard_number_aliases(clause.standard, clause.edition):
        search = {"standard_number": standard, "edition": clause.edition, "clause_number": clause.clause}
        for filters in (search, {**search, "statuses": ["current", "unknown"]}):
            targets.add(knowledge_search_key({"name": operation, "args": {"search_request": filters}})["target"])
    exact = [row for row in rows if row["target"] in targets]
    if not exact:
        return False
    revision = await asyncio.to_thread(standard_search_revision, control.store.owner, scope)
    current = [row for row in exact if revision and row.get("source_revision") == revision]
    for row in current:
        statuses = {item.get("status") for item in row.get("source_statuses", {}).values()}
        if row.get("outcome") != "empty" or row.get("candidates") or not ("empty" in statuses <= {"empty", "not_configured"}):
            return False
    return bool(current)


async def trusted_handoff(control, call, message):
    if message.name != call["name"] or message.tool_call_id != call["id"]:
        return False
    arguments_hash = canonical_json_hash(call.get("args") or {})
    call_id = canonical_json_hash([control.store.run_id, "lead", call["id"]])
    saved = await control.store.receipt(call_id)
    return bool(saved and saved["state"] == "completed"
                and saved["arguments_hash"] == arguments_hash
                and (saved["response"] or {}).get("name") == message.name
                and saved["response"].get("tool_call_id") == message.tool_call_id
                and saved["response"].get("content") == message.content)


def _enqueue(ctx, kind, tool, call_id, binding):
    item = {"kind": kind, "tool": tool, "call_id": call_id, "binding": binding}
    if item not in ctx.queue:
        ctx.queue.append(item)


def _plan_page(ctx, action, data, message):
    selected = data.get("selected_node") or {}
    page = selected.get("delivery_page") or {}
    node = selected.get("result") or {}
    definition = selected.get("definition") or {}
    if not ctx.queue or ctx.queue[0]["kind"] != "plan_semantic_review":
        return
    binding = ctx.queue[0]["binding"]
    if (data.get("plan_id") != binding["plan_id"] or action.get("inspect_plan_id") != binding["plan_id"]
            or definition.get("node_id") != binding["node_id"] or node.get("node_id") != binding["node_id"]
            or page.get("answer_sha256") != binding["answer_sha256"] or page.get("offset") != binding["offset"]
            or type(data.get("revision")) is not int):
        ctx.queue.clear()
        return failed("计划复核页与原交付不匹配。")
    if data["revision"] < binding["revision"] or (page.get("next_offset") is not None and page["next_offset"] <= binding["offset"]):
        return failed("计划复核页未向前推进。")
    binding["revision"] = data["revision"]
    binding["task"] = definition["task"]
    binding["pages"].append((message.id, canonical_json_hash(message.content)))
    binding["offset"] = page.get("next_offset")
    if not page.get("complete_text_read") and binding["offset"] is None:
        return failed("未取得完整计划交付。")


async def _plan(ctx, action, data, message):
    plan_id = data.get("plan_id")
    if not isinstance(plan_id, str):
        return
    if action.get("nodes"):
        ctx.progress.setdefault("plans", {})[plan_id] = message.tool_call_id
    if type(data.get("revision")) is not int:
        return
    if action.get("inspect_node_id"):
        if (not ctx.queue and not (ctx.control and ctx.control.state.get("delivery_only"))
                and message.tool_call_id == next(reversed(ctx.delegated_calls))
                and message.tool_call_id in ctx.bound_calls and action.get("inspect_plan_id") == plan_id
                and (data.get("selected_node") or {}).get("definition", {}).get("node_id") == action["inspect_node_id"]
                and any(goal.operation == "execute_plan" for goal in ctx.goals)):
            ctx.feedback["dispatch"] = ctx.dispatch_feedback = "已读取所选计划节点。仅在原计划范围内核对当前修订和完整交付。"
        return _plan_page(ctx, action, data, message)
    key = message.tool_call_id
    if key not in ctx.bound_calls:
        return
    ctx.queue[:] = [q for q in ctx.queue if q["binding"].get("plan_id") != plan_id]
    if any(n.get("state") == "waiting_approval" or delegation_effect_unknown(n) for n in data.get("nodes", ())):
        return
    revision = data["revision"]
    if (data.get("status") == "completed" and ctx.plan_store and ctx.plan_input_reply and len(ctx.goals) == 1
            and action.get("resume_plan_id") == plan_id and ctx.plan_input_reply[0]["plan_id"] == plan_id
            and ctx.plan_input_reply[1] is not None and not isinstance(ctx.plan_input_reply[1], dict)):
        answer = await _completed_read_only_plan_answer(ctx.plan_store, plan_id, revision, supplied=ctx.plan_input_reply[1])
        if answer:
            row = GoalResult(goal_id=ctx.goals[0].id, answer=answer, source_call_ids=[key])
            return await reviewed_reply(ctx, AIMessage(content=""), "professional", answer, [row])
    if data.get("status") not in {"blocked", "review_required"}:
        return
    questions = []
    missing = []
    if data.get("coordination_version") == 1:
        questions.extend({**q, "coordination_version": 1} for q in data.get("input_questions", ()) if isinstance(q, dict))
    for n in data.get("nodes", ()):
        nid = n["node_id"]
        if nid in data.get("resumable_nodes", [nid]):
            for gap in _pending_plan_inputs(n):
                if "coordination_version" not in data:
                    questions.append({"plan_id": plan_id, "revision": revision, "node_id": nid,
                                      "field": gap.field, "question": gap.question})
                elif gap.gap_id and not questions:
                    missing.append({"node_id": nid, "missing_inputs": [gap.model_dump(mode="json")]})
        if n.get("state") == "review_required" and n.get("answer_sha256"):
            _enqueue(ctx, "plan_semantic_review", ctx.plan_tool.name, message.tool_call_id, {
                "plan_id": plan_id, "revision": data["revision"], "node_id": n["node_id"],
                "answer_sha256": n["answer_sha256"], "offset": 0, "pages": [],
                "reason": n.get("reason"), "task": n.get("execution_task")})
    if ctx.plan_store and ctx.clarification_allowed and questions:
        _enqueue(ctx, "plan_question", "ask_clarification", key, questions[0])
    elif missing:
        _enqueue(ctx, "plan_input_review", "resume_plan", key, {"plan_id": plan_id, "revision": revision, "nodes": missing})


def _blocked_lookup(goal, diagnostic, *, multiple):
    """Label a gap with user-authored codes only, never with worker or runtime metadata."""
    heading = goal.text if multiple else ""
    if goal.web:
        codes = dict.fromkeys(
            code for span in (worker_scope(goal.text), *goal.worker_context)
            for code in re.findall(r"(?<![A-Za-z0-9._/@=-])[A-Za-z][A-Za-z0-9_-]{1,63}(?![A-Za-z0-9_/@-])", span)
            if any(c.isdigit() for c in code) and code not in heading
        )
        if codes:
            heading = (heading + "\n用户提供的标识：" + "、".join(codes)).lstrip()
    return f"{heading}\n{diagnostic}" if heading else diagnostic


async def _record(ctx, action, message, data, wrapper, succeeded):
    key = message.tool_call_id
    node_id = wrapper.get("node_id")
    value = wrapper.get("data") or {}
    if not isinstance(value, dict):
        return
    order = action
    if node_id:
        origin = (ctx.progress or {}).get("plans", {}).get(data.get("plan_id"), key)
        source = action_of(ctx.delegated_calls.get(origin, {})) or action
        order = next((n for n in source.get("nodes", ()) if n.get("node_id") == node_id), {})
    ids = order.get("user_goal_ids", [])
    if (takeover := ctx.takeovers.get(key)) and action.get("resume_plan_id") == data.get("plan_id") == takeover["plan_id"]:
        if node_id not in [*data.get("resumed_nodes", ()), *data.get("reviewed_nodes", ())]:
            return
        ids = [takeover["goal_id"]]
    matched = assigned_goals(ctx.goals, order.get("task", ""), web=bool(value.get("research")), declared=ids, bound=key in ctx.bound_calls)
    receipt = value.get("delegation_receipt") or wrapper.get("delegation_receipt") or {}
    actions = receipt.get("actions", [])
    ready = (succeeded and (not node_id or wrapper.get("state") == "completed")
             and value.get("execution_status") == "completed" and bool(value.get("answer") or value.get("result_ref"))
             and receipt.get("schema_version") == "ndt-delegation-receipt-v1"
             and not delegation_effect_unknown(wrapper, value) and not delegation_rejection(value, receipt))
    expert_id = None
    if "expert_handoff" in value:
        try:
            handoff = ExpertHandoff.model_validate(value["expert_handoff"])
        except ValidationError:
            return
        if (handoff.delegation_id != receipt.get("delegation_id") or handoff.expert != receipt.get("expert")
                or handoff.task_fingerprint != receipt.get("task_fingerprint") or handoff.node_id != node_id
                or handoff.user_goal_ids and set(handoff.user_goal_ids) != set(ids)):
            return
        if handoff.execution_status == "completed" and not delegation_effect_unknown(wrapper, value):
            expert_id = handoff.delegation_id
            # A completed negative assessment remains a review even when its plan node cannot advance.
            if handoff.quality_review and not any(a.get("state") == "waiting_approval" for a in actions):
                ready = True
    ref = value.get("research")
    packet = value.get("knowledge_evidence") or {}
    group = ctx.candidate_group
    if group:
        from app.ndt.kb.search_results import complete_candidate_references
        candidates = complete_candidate_references(receipt, group)
    for goal in ctx.goals:
        if goal.id not in matched:
            continue
        outcome = ctx.outcomes.setdefault(goal.id, {"receipts": [], "gaps": []})
        if any(b["call_id"] == key and b["node_id"] == node_id for b in outcome["receipts"]):
            continue
        valid = ready
        if node_id and key in ctx.bound_calls and wrapper.get("reason") == "human_input_required":
            outcome["gaps"].append("计划尚缺所需的输入或参数确认。")
            outcome["blocked"] = True
            valid = False
        for a in actions:
            refs = a.get("output_refs") or {}
            issue = (refs.get("document_rejection") or {}).get("message")
            if (a.get("state") == "failed" and refs.get("effect_status") == "not_started" and issue
                    and a.get("operation") in {"draft_create", "draft_update"}):
                outcome["gaps"].append(issue)
                outcome["blocked"] = True
                valid = False
        if ctx.coordination_version == 1 and key in ctx.bound_calls and read_only_handoff(value, receipt):
            if (goal.output == "analysis" and goal.operation == "compute" and any(
                    a.get("operation") in {"capabilities", "software_catalog"} and a.get("state") == "succeeded"
                    and (a.get("output_refs") or {}).get("analysis_available") is False for a in actions)):
                outcome["gaps"].append("当前环境没有可执行的分析能力，尚未取得这项分析的可核验结果。")
                outcome["blocked"] = True
                valid = False
            if not node_id and succeeded and value.get("stage_outcome") == "blocked":
                child = ctx.control.state["children"].get(receipt.get("delegation_id")) or {}
                report = child.get("stage_report") or {}
                if report.get("outcome") == "blocked" and set(child.get("budget_goal_ids", [])) == set(matched):
                    outcome["questions"] = [m["question"] for m in report.get("missing_inputs", ())
                                            if m.get("kind") == "user_input" and m.get("question")]
        pending = False
        if goal.web and not ref:
            descriptor = ctx.dispatches.get(key, {}).get("composition")
            child = ctx.control.state.get("children", {}).get(receipt.get("delegation_id"), {}) if ctx.control else {}
            valid &= bool(descriptor and value.get("result_ref") and ctx.research_run and key in ctx.bound_calls
                          and child.get("public_composition") == descriptor and descriptor.get("scope_key") == ctx.scope_key
                          and canonical_json_hash(action) == descriptor.get("action_sha256"))
            if valid:
                try:
                    ctx.research_run.validate_composition(ctx.task_contract, descriptor)
                except PermissionError:
                    valid = False
        if ref:
            safe = (ctx.research_run is not None and receipt.get("schema_version") == "ndt-delegation-receipt-v1"
                    and not delegation_effect_unknown(wrapper, value) and read_only_handoff(value, receipt))
            review_only = (safe and node_id and succeeded and wrapper.get("state") == "review_required"
                           and value.get("execution_status") == "completed" and key in ctx.bound_calls)
            if safe and (valid or review_only) and key in ctx.bound_calls:
                _research_scope(ctx, ref, matched)
            status, diagnostic = ctx.research_run.reviewed_handoff(ref) if safe else (None, None)
            valid = safe and (valid or status == "complete" and not node_id and value.get("execution_status") == "failed")
            if status == "diagnostic":
                outcome["gaps"].append(_blocked_lookup(goal, diagnostic, multiple=len(ctx.goals) > 1))
                valid = False
            if (valid or review_only) and (status is None or any(p["research_id"] == ref["research_id"] and p["batch"] == ref["batch"]
                                                                 for p in ctx.research_run.pending_reviews())):
                _enqueue(ctx, "research_review", "research_review", key, {
                    "research_id": ref["research_id"], "batch": ref["batch"]})
                pending = True
            elif (review_only and status == "complete" and not wrapper.get("answer_sha256")
                  and key == next(reversed(ctx.delegated_calls)) and (plan_id := data.get("plan_id"))):
                ctx.feedback["dispatch"] = ctx.dispatch_feedback = f"网页资料已复核。仅接续原计划 {plan_id}，再次核对计划节点状态。"
        # A mixed job can return reviewable public facts even when the
        # independent project read is missing. Keep the local branch blocked.
        if goal.need == "project" and not takeover:
            valid &= any(item.get("state") == "succeeded" and item.get("operation") in READ_ONLY_OPERATIONS |
                {"draft_create", "draft_update", "submit", "result_publish", "demo_calculate"} for item in actions)
        if (not group and not ref and any(a.get("operation") in {"search_public_standards", "search_private_standards"}
                            and a.get("state") == "succeeded" for a in actions)
                and not packet.get("sources") and packet.get("status") != "paged"
                and not any(a.get("operation") in {"read_public_standard", "read_private_standard"} for a in actions)):
            valid = False
            outcome["gaps"].append("检索回执未附可核验的条款原文，不能由目录信息推断技术要求。")
        if group and goal.id == group.catalog_id:
            valid &= bool(candidates)
        elif goal.need == "standard" and not ref and packet.get("status") != "paged":
            valid &= _observed_lookup(value, standard=True, clauses=ctx.goal_clauses.get(goal.id))
            if group:
                valid &= any(canonical_json_hash(s.get("reference")) in candidates
                             for s in group.clause.sources(packet.get("sources", [])))
        if valid and packet.get("status") == "paged":
            pending = True
            if ctx.knowledge_handoffs:
                _enqueue(ctx, "knowledge_handoff", "read_knowledge_handoff", key, {
                    "handoff_id": packet["handoff_id"], "manifest_sha256": packet["manifest_sha256"], "page": 0})
        if valid and packet.get("handoff_id") and ctx.knowledge_handoffs:
            try:
                await asyncio.to_thread(ctx.knowledge_handoffs.verify_sources, packet)
            except (KeyError, PermissionError, ValueError):
                valid = False
        if not valid and goal.need == "standard" and not ref:
            outcome["gaps"].append(ground_clauses("", ctx.goal_clauses.get(goal.id, ()), [])
                                   or "本轮标准库检索未取得所问条款的可核验原文。")
        if not valid and wrapper.get("state") == "review_required":
            outcome["gaps"].append("计划已保留，需复核该节点的交付原文后继续。")
        outcome["receipts"].append({"call_id": key, "node_id": node_id, "message_id": message.id,
            "digest": canonical_json_hash(message.content), "research": ref, "expert_id": expert_id, "pages": [],
            "state": "blocked" if not valid else "pending" if pending else "completed",
            "result_ref": value.get("result_ref") if not node_id else None})


def _review_output(ctx, message):
    if not ctx.queue or ctx.queue[0]["tool"] != message.name:
        return
    if message.name == "research_review":
        # A source page or a correction does not settle the review. The ledger
        # can also accept several batches in a single submission.
        run = ctx.research_run
        pending = {(p["research_id"], p["batch"]) for p in run.pending_reviews()}
        for branch in ctx.branches():
            ref = branch["research"]
            if ref and branch["state"] == "pending" and (ref["research_id"], ref["batch"]) not in pending:
                status, _ = run.reviewed_handoff(ref)
                branch["state"] = "completed" if status in {"complete", "partial"} else "blocked"
        ctx.queue[:] = [q for q in ctx.queue if q["kind"] != "research_review"
                        or (q["binding"]["research_id"], q["binding"]["batch"]) in pending]
        return
    item = ctx.queue.pop(0)
    binding = item["binding"]
    success = message.status != "error"
    for branch in ctx.branches():
        if branch["state"] != "pending":
            continue
        if item["kind"] == "knowledge_handoff" and branch["call_id"] == item["call_id"]:
            try:
                page = json.loads(message.content)
                if not success or not all(page.get(k) == v for k, v in binding.items()):
                    raise ValueError
                branch["pages"].append({"id": message.id, "call_id": message.tool_call_id, "digest": canonical_json_hash(message.content)})
                if page.get("all_pages_read"):
                    branch["state"] = "completed"
                elif type(page.get("next_page")) is int and page["next_page"] != binding["page"]:
                    _enqueue(ctx, item["kind"], item["tool"], item["call_id"], {**binding, "page": page["next_page"]})
                else:
                    raise ValueError
            except (TypeError, ValueError):
                branch["state"] = "blocked"


async def record_outputs(ctx, messages, *, authenticated=False):
    """The caller passes only actual ToolNode results or authenticated replay messages."""
    reports = []
    for message in messages:
        if not isinstance(message, ToolMessage):
            continue
        if message.name not in LEAD_MESSAGES:
            if authenticated:
                _review_output(ctx, message)
            continue
        call = ctx.delegated_calls.get(message.tool_call_id)
        if not call or call["name"] != message.name or (not ctx.control and not authenticated):
            continue
        try:
            result = json.loads(message.content)
        except (TypeError, ValueError):
            continue
        if not isinstance(result, dict):
            continue
        if message.status == "error":
            if (authenticated and message.tool_call_id in ctx.bound_calls and result.get("tool_call_id") == message.tool_call_id
                    and result.get("error_code") == "subagent_response_limit"):
                # A queued review owns its resume_plan retry. Do not also ask dispatch to resubmit it.
                approvals = (q["binding"].get("approved_decision", {}) for q in ctx.queue)
                if not any(message.tool_call_id in approved.get("attempt_call_ids", ()) for approved in approvals):
                    ctx.feedback.setdefault("deferred", []).append(message.tool_call_id)
                continue
            if action_of(call).get("operation") != "plan" or result.get("state") not in {"blocked", "failed"}:
                continue
        if ctx.control and not await trusted_handoff(ctx.control, call, message):
            continue
        if not isinstance(data := result.get("data"), dict):
            continue
        action = action_of(call)
        succeeded = result.get("state") == "succeeded"
        if action["operation"] == "plan":
            if ctx.progress is None:
                ctx.progress = {"turn": ctx.user_turn_id}
            if stopped := await _plan(ctx, action, data, message):
                return stopped
            blocked = any(n.get("state") == "waiting_approval" or delegation_effect_unknown(n) for n in data.get("nodes", ()))
            for node in data.get("nodes", ()):
                await _record(ctx, action, message, data, node, not blocked)
        else:
            await _record(ctx, action, message, data, result, succeeded)
        for source in [result, *data.get("nodes", ())]:
            packet = source.get("data") or {}
            actions = packet.get("delegation_receipt", {}).get("actions", [])
            if any(a.get("operation") in {"draft_create", "draft_update"} and
                   (a.get("output_refs") or {}).get("deliverable_kind") == "report" for a in actions):
                reports.append({"call_id": message.tool_call_id, "node_id": source.get("node_id")})
    if reports and hasattr(ctx.operations, "review_report_delivery"):
        _enqueue(ctx, "report_review", "report_source_review", reports[0]["call_id"], {"sources": reports})
    if not ctx.queue and ctx.outcomes and not any(ctx.branches(completed=True)):
        outcomes = [ctx.outcomes.get(g.id, {}) for g in ctx.goals]
        if all(o.get("blocked") for o in outcomes):
            rows = [GoalResult(goal_id=g.id, status="gap", answer=ctx.outcomes[g.id]["gaps"][0]) for g in ctx.goals]
            return await reviewed_reply(ctx, AIMessage(content=""), "professional",
                                        "\n".join(dict.fromkeys(row.answer for row in rows)), rows)
        questions = {q for o in outcomes for q in o.get("questions", [])}
        if (ctx.clarification_allowed and len(questions) == 1 and all(o.get("questions") for o in outcomes)
                and all(g.need == "self_contained" and not g.input_refs for g in ctx.goals)):
            _enqueue(ctx, "plan_question", "ask_clarification", "", {"question": questions.pop()})
    order = ["knowledge_handoff", "research_review", "plan_question", "plan_input_review", "plan_semantic_review", "report_review"]
    ctx.queue.sort(key=lambda item: order.index(item["kind"]))


async def _submit_plan_review(ctx, b, text, definition):
    node = {"node_id": b["node_id"], "reason": b["reason"], "answer_sha256": b["answer_sha256"],
            "next_offset": b["offset"], "complete_text_read": b["offset"] is None, "task": b["task"]}
    scope = {"plan_id": b["plan_id"], "revision": b["revision"], "nodes": {b["node_id"]: node}}
    messages = [*ctx.request.messages, HumanMessage(name="plan_review_scope", content="只复核此节点的当前交付。\n" +
                                                  json.dumps([scope], ensure_ascii=False))]
    evidence = {"task": b["task"], "delivery": text}
    if upstream := definition.get("depends_on"):
        evidence["depends_on"] = upstream
    req = select_tools(ctx.request, tools=[ctx.plan_tool], tool_choice=ctx.plan_tool.name,
        messages=[*messages, HumanMessage(name="plan_semantic_review", content=json.dumps(evidence, ensure_ascii=False))])
    response = await ctx.invoke(req)
    if isinstance(response, ServerResponse):
        return response
    msg = response.result[-1]
    try:
        call, = msg.tool_calls
        if call["name"] != ctx.plan_tool.name or msg.invalid_tool_calls or not call.get("id"):
            raise ValueError
        decision = PlanSemanticReview.model_validate(call["args"])
    except ValueError:
        decision = None
    if ctx.task_contract is not None:
        verdict = ({"kind": "plan_semantic_review", "call_id": call["id"], **decision.model_dump()}
                   if decision else {"kind": "plan_review_rejected"})
        with ctx.control.state_lock:
            audit = ctx.control.state.setdefault("coordination_audit", [])
            audit.append({**verdict, **{key: b[key] for key in ("plan_id", "revision", "node_id", "answer_sha256")}})
        await ctx.control.persist()
    if not decision or decision.decision == "hold":
        pause = "暂缓签收" if decision else "未取得有效复核决定"
        reason = f"计划 {b['plan_id']} {pause}，已保留现有交付，等待复核。"
        rows = [GoalResult(goal_id=g.id, status="gap", answer=reason) for g in ctx.goals]
        reply = await reviewed_reply(ctx, msg, "professional", reason, rows)
        reply.result[-1].additional_kwargs[_PLAN_REVIEW_PENDING] = b["plan_id"]
        return reply
    b["approved_decision"] = {"call_id": call["id"], "note": decision.note, "answer_sha256": b["answer_sha256"],
                              "attempt_call_ids": [call["id"]]}


async def _plan_review(ctx, item):
    b = item["binding"]
    action = {"operation": "plan", "expected_revision": b["revision"]}
    if b["offset"] is not None:
        uid = uuid4().hex
        action.update(inspect_plan_id=b["plan_id"], inspect_node_id=b["node_id"], inspect_offset=b["offset"],
                      inspect_answer_sha256=b["answer_sha256"])
    else:
        records = {m.id: m for m in ctx.turn if isinstance(m, ToolMessage)}
        if any(key not in records or canonical_json_hash(records[key].content) != digest for key, digest in b["pages"]):
            return failed("已读取的复核页发生变化。")
        pages = [json.loads(records[key].content)["data"]["selected_node"] for key, _ in b["pages"]]
        text = "".join(p["result"]["data"]["answer"] for p in pages)
        if content_hash(text) != b["answer_sha256"]:
            return failed("计划复核原文与交付摘要不一致。")
        approved = b.get("approved_decision")
        if approved and approved.get("answer_sha256") == b["answer_sha256"]:
            # Keep the review identity stable while giving each tool response a distinct request.
            uid = uuid4().hex
            approved.setdefault("attempt_call_ids", [approved["call_id"]]).append(uid)
        else:
            if reply := await _submit_plan_review(ctx, b, text, pages[-1]["definition"]):
                return reply
            approved = b["approved_decision"]
            uid = approved["call_id"]
        action.update(resume_plan_id=b["plan_id"], reviewed_nodes=[{"node_id": b["node_id"],
            "answer_sha256": b["answer_sha256"], "note": approved["note"]}])
    metadata = {"ndt_dispatch_scope": ctx.scope_key, "ndt_delivery_validated": True}
    if takeover := ctx.takeovers.get(item["call_id"]):
        metadata["ndt_plan_takeovers"] = {uid: takeover}
    return ModelResponse(result=[AIMessage(content="", additional_kwargs=metadata,
        tool_calls=[dispatch_call(ctx, action, uid)])])


async def _report_review(ctx, item):
    """Load saved versions in report scope. No report pages enter a sibling review."""
    from app.ndt.report_review import review_report_handoff

    records = {(m.id, m.tool_call_id): m for m in ctx.turn if isinstance(m, ToolMessage)}
    sources = {(r["call_id"], r["node_id"]) for r in item["binding"]["sources"]}
    owned = {g.id: b for g in ctx.goals for b in ctx.branches(g.id) if (b["call_id"], b["node_id"]) in sources}
    if not owned:
        return failed("报告缺少与本次工单一致的回执。")
    actions = [action for b in owned.values() for action in branch_value(b, records).get("delegation_receipt", {}).get("actions", [])]
    report = (await ctx.operations.review_report_delivery({"delegation_receipt": {"actions": actions}})).get("report_delivery")
    if not report:
        return failed("报告交付版本无法核实。")
    parallel = len(owned) < len(ctx.goals)
    if report["status"] == "passed":
        response = await review_report_handoff(ctx.request, ctx.invoke, ctx.operations, report,
            research_run=ctx.research_run, approval_middleware=ctx.approval_middleware, parallel_delivery=parallel)
        message = response.result[-1]
        passed = message.additional_kwargs.get("report_source_review", {}).get("delivery_status") == "passed"
    else:
        passed = False
        message = AIMessage(content=report["summary"], additional_kwargs={"ndt_report_recovery_stopped": True})
    for gid, branch in owned.items():
        ctx.report_rows[gid] = GoalResult.model_construct(goal_id=gid, answer=message.text,
            source_call_ids=[branch["call_id"]] if passed else [], status="completed" if passed else "gap")
    ctx.queue.remove(item)
    if not parallel:
        return await reviewed_reply(ctx, message, "formal_document", message.text, [ctx.report_rows[g.id] for g in ctx.goals])
    visible = [{"goal_id": g.id, "task": g.text, "receipts": [
        {"call_id": b["call_id"], "answer": branch_value(b, records).get("answer", "") if not b["result_ref"] else ""}
        for b in ctx.branches(g.id, completed=True)]} for g in ctx.goals if g.id not in owned]
    ctx.request = ctx.request.override(messages=[HumanMessage(name="report_parallel_delivery", content=
        "仅复核这些独立目标，报告已单独审阅。\n" + json.dumps(visible, ensure_ascii=False))])
    result = await delivery(ctx)
    if result and result.result[-1].additional_kwargs.get("ndt_delivery"):
        result.result[-1].additional_kwargs.update(message.additional_kwargs)
    return result


def _research_scope(ctx, ref, assigned, gaps=None):
    questions = goal_review_questions(ctx.goals)
    goals = {g.id: questions[g.id] for g in ctx.goals if g.web or g.id in assigned and g.need == "standard"}
    standard = any(g.id in assigned and g.need == "standard" for g in ctx.goals)
    fields = {g.id: g.constraints["catalog_fields"] for g in ctx.goals if g.id in goals and g.constraints.get("catalog_fields")}
    if not set(assigned) <= goals.keys():
        return [], []
    return ctx.research_run.goal_review_handoff(ref, ctx.scope_key, goals, sorted(assigned),
        standard_lookup=standard, reviewed_gaps=gaps, catalog_fields=fields)


def _settle_covered_reviews(ctx):
    """A missing field in one review need not be resubmitted if a sibling already proved it."""
    run = ctx.research_run
    corrections = {(p["research_id"], p["batch"]): set(p["pending_user_goals"])
                   for p in run.pending_reviews() if p.get("pending_user_goals")}
    if not corrections:
        return
    assigned = {}
    for gid in ctx.outcomes:
        for b in ctx.branches(gid):
            if b["state"] != "blocked" and b["call_id"] in ctx.bound_calls and (ref := b["research"]):
                assigned.setdefault((ref["research_id"], ref["batch"]), set()).add(gid)
    proved = set()
    for (rid, batch), ids in assigned.items():
        ref = {"research_id": rid, "batch": batch}
        if run.reviewed_handoff(ref)[0] not in {"partial", "complete"}:
            continue
        _, facts = _research_scope(ctx, ref, ids)
        proved.update(f["goal_id"] for f in facts if f["status"] == "completed")
    covered = {key for key, missing in corrections.items() if missing <= proved}
    for branch in ctx.branches():
        if (ref := branch["research"]) and branch["state"] == "pending" and (ref["research_id"], ref["batch"]) in covered:
            branch["state"] = "completed"
    ctx.queue[:] = [q for q in ctx.queue if q["kind"] != "research_review"
                    or (q["binding"]["research_id"], q["binding"]["batch"]) not in covered]


async def _lookup_result(ctx):
    """Only lead-reviewed facts may settle a public goal, including facts found by another assignment."""
    if (not ctx.goals or ctx.formal_draft or any(g.web and not ctx.web_search_enabled for g in ctx.goals)
            or any(mark.get("composition") for mark in ctx.dispatches.values())
            or not all(g.web or g.need == "standard" for g in ctx.goals)
            or not all(ctx.outcomes.get(g.id, {}).get("receipts") for g in ctx.goals)):
        return None
    messages = {(m.id, m.tool_call_id): m for m in ctx.turn if isinstance(m, ToolMessage)}
    gaps, findings = {}, {g.id: [] for g in ctx.goals}
    seen = set()
    for g in ctx.goals:
        for branch in ctx.branches(g.id):
            key = branch["call_id"]
            if not (ref := branch["research"]):
                if branch["state"] == "completed":
                    return None  # a local read or an accepted composition requires its own delivery review
                continue
            if not ctx.research_run or branch["state"] == "blocked" or (key, branch["node_id"]) in seen:
                continue
            seen.add((key, branch["node_id"]))
            branch_value(branch, messages)
            status, diagnostic = ctx.research_run.reviewed_handoff(ref)
            if status not in {"complete", "partial"}:
                continue
            task = ctx.research_run.tasks[ref["research_id"]]
            if not task.goal_review_scope and diagnostic and len(ctx.goals) == 1 and g.web:
                findings[g.id].append((key, diagnostic, "partial"))
                continue
            if not task.goal_review_scope:
                return None
            if key not in ctx.bound_calls or task.goal_review_scope.get("key") != ctx.scope_key:
                continue
            assigned = [gid for gid in ctx.outcomes if any(b["research"] == ref for b in ctx.branches(gid))]
            _, facts = _research_scope(ctx, ref, assigned, gaps)
            for fact in facts:
                text = f"{fact['statement']} 原文「{fact['quote']}」[来源]({url_quote(fact['url'], safe=':/?&=%#')})"
                findings[fact["goal_id"]].append((key, text, fact["status"]))
    rows = []
    for goal in ctx.goals:
        gid = goal.id
        found = findings[gid]
        gap = gaps.get(gid)
        if found:
            status = "partial" if gap or all(s == "partial" for _, _, s in found) else "completed"
            answer = "\n".join(dict.fromkeys(text for _, text, _ in found))
            if status == "partial":
                answer += "\n仍待核验：" + (gap or "尚缺完整依据。")
            rows.append(GoalResult(goal_id=gid, status=status, answer=answer,
                source_call_ids=list(dict.fromkeys(k for k, _, _ in found))))
            continue
        if goal.need == "standard" and not any(b["research"] for b in ctx.branches(gid)):
            packets = [branch_value(b, messages) for b in ctx.branches(gid) if b["call_id"] in ctx.bound_calls and b["node_id"] is None]
            local = [p["delegation_receipt"] for p in packets if standard_observations(p)
                     and read_only_handoff(p, p["delegation_receipt"])]
            if not local:
                return None
            if order := standard_web_order(ctx, goal):
                return order
            clauses = ctx.goal_clauses.get(gid, ())
            gap = ground_clauses("", clauses, []) or "本轮标准库检索未取得所问条款的可核验原文。"
            if goal.constraints.get("on_miss") == "stop":
                phases = {r.get("delegation_id") for r in local}
                if await _confirmed_empty_standard_search(ctx.control, phases, goal, clauses):
                    gap = gap.replace("本轮未取得可核验原文。", "本轮在所查标准库中未找到原文。")
            elif not ctx.local_only and not goal.constraints.get("library") and not ctx.web_search_enabled:
                gap += "\n" + WEB_SEARCH_DISABLED_NOTICE
            else:
                gap += "\n请提供对应版本和条款页，以便核对。"
        if not gap and not ctx.outcomes[gid]["gaps"] and not seen:
            return None
        rows.append(GoalResult(goal_id=gid, status="gap", answer=gap or "\n".join(ctx.outcomes[gid]["gaps"]) or goal.gap))
    if len(rows) == 1 and ctx.goals[0].web and rows[0].status == "completed":
        return None
    answer = shared_goal_table(ctx.goals, rows) or "\n\n".join(dict.fromkeys(row.answer for row in rows))
    return await reviewed_reply(ctx, AIMessage(content=""), "professional", answer, rows)


async def review(ctx):
    if ctx.queue and ctx.queue[0]["kind"] == "research_review":
        _settle_covered_reviews(ctx)
    if not ctx.queue:
        from app.ndt.orchestrator.dispatch import dependency_coordination, dispatch_composition, pending_research
        missing = (ctx.outcomes and ctx.action_available and not ctx.formal_draft
                   and all(g.web or g.need == "standard" for g in ctx.goals)
                   and any(g.id not in ctx.outcomes for g in ctx.goals))
        if missing or ctx.feedback.get("deferred") or ctx.dispatch_feedback or dependency_coordination(ctx) or pending_research(ctx):
            ctx.next_stage = "dispatch"
            return None
        if order := await dispatch_composition(ctx):
            return order
        if result := await _lookup_result(ctx):
            return result
        ctx.next_stage = "delivery"
        return None
    item = ctx.queue[0]
    if item["kind"] == "plan_semantic_review":
        return await _plan_review(ctx, item)
    if item["kind"] == "plan_question":
        question = item["binding"]
        if question.get("coordination_version") == 1:
            try:
                saved = await ctx.plan_store.read(question["plan_id"])
                current = next((q for q in plan_input_questions(saved) if q["review_id"] == question["review_id"]), None)
                if not current or any(question.get(k) != v for k, v in current.items()):
                    raise PlanConflictError("Question changed")
            except (PlanConflictError, PlanNotFoundError, PermissionError):
                return failed("计划状态已变化，尚未发出补充问题。请接续核对最新计划。")
        uid = question.get("call_id") or uuid4().hex
        call = {"name": "ask_clarification", "id": uid, "args": {"question": question["question"], "clarification_type": "missing_info"}}
        metadata = {_PLAN_CLARIFICATION: {**question, "turn": ctx.user_turn_id, "call_id": uid}} if question.get("plan_id") else {}
        return ModelResponse(result=[AIMessage(content="", tool_calls=[call], additional_kwargs=metadata)])
    if item["kind"] == "plan_input_review":
        from app.ndt.orchestrator.dispatch import accept_dispatch
        instructions = "逐项核对必要输入、原始来源和接收节点，不能仅根据字段名或问题相同合并。仅用原计划的 reviewed_inputs 保存复核。\n"
        tools = [t for t in ctx.request.tools if t.name in {"resume_plan", "ndt_action"}]
        request = select_tools(ctx.request, tools=tools, tool_choice=tools[0].name if tools else None,
            messages=[*ctx.request.messages, HumanMessage(name="plan_input_review", content=instructions + json.dumps([item["binding"]], ensure_ascii=False))])
        ctx.response = await ctx.invoke(request)
        if isinstance(ctx.response, ServerResponse):
            return ctx.response
        ctx.message = ctx.response.result[-1]
        calls = ctx.message.tool_calls
        if len(calls) == 1 and (action := action_of(calls[0])) and action.get("reviewed_inputs") and (
                action.get("resume_plan_id") == item["binding"]["plan_id"] and action.get("expected_revision") == item["binding"]["revision"]):
            return await accept_dispatch(ctx)
        return failed("计划输入未核实，未执行操作。")
    if item["kind"] == "knowledge_handoff":
        return ModelResponse(result=[AIMessage(content="", tool_calls=[{
            "name": item["tool"], "args": item["binding"], "id": uuid4().hex}])])
    if item["kind"] == "report_review":
        return await _report_review(ctx, item)
    run = ctx.research_run
    refs = {(q["binding"]["research_id"], q["binding"]["batch"]) for q in ctx.queue if q["kind"] == "research_review"}
    assigned_by_batch = {ref: [gid for gid in ctx.outcomes if any(b["research"] and
        (b["research"]["research_id"], b["research"]["batch"]) == ref for b in ctx.branches(gid))] for ref in refs}
    questions = goal_review_questions(ctx.goals)
    goals = {g.id: questions[g.id] for g in ctx.goals if g.web or g.need == "standard" and any(
        g.id in assigned for assigned in assigned_by_batch.values())}
    pages = {}
    for (rid, batch), assigned in assigned_by_batch.items():
        ref = {"research_id": rid, "batch": batch}
        sources, _ = _research_scope(ctx, ref, assigned)
        if sources:
            pages[rid] = (batch, sources)
    pending = [p for p in run.pending_reviews() if (p["research_id"], p["batch"]) in refs]
    if not pending or run.review_stalled():
        ctx.queue[:] = [q for q in ctx.queue if q["kind"] != "research_review"]
        ctx.next_stage = "review"
        return None
    req = select_tools(ctx.request, tools=[run.review_tool()], tool_choice="research_review",
        messages=[*ctx.request.messages, HumanMessage(name="research_review_context",
            content="仅按已读正文复核各目标，逐项提交证据和缺口。" + run.review_retry_hint + "\n" + json.dumps(pending, ensure_ascii=False))])
    req, binding = run.bind_review_request(req, refs, goals, pages)
    response = await ctx.invoke(req)
    if isinstance(response, ServerResponse):
        return response
    msg = response.result[-1]
    if prepared := run.review_submission_failure(msg, binding):
        if run.is_review_retry(prepared):
            ctx.next_stage = "review"
            ctx.feedback["review"] = {"reason": run.review_retry_hint}
        elif not prepared.tool_calls:
            return await _lookup_result(ctx) or failed(prepared.text)
        return ModelResponse(result=[prepared])
    if not msg.tool_calls or any(c["name"] != "research_review" for c in msg.tool_calls):
        return failed()
    return ModelResponse(result=[msg.model_copy(update={"content": ""})])
