import json
import re
from collections import defaultdict
from urllib.parse import quote as url_quote

from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.ndt.tool_protocol import action_of
from deerflow.tools.ndt_protocol import NATIVE_MESSAGES
from app.ndt.contract_delivery import resolve_result_review, result_review_context
from app.ndt.delegation import delegation_rejection, read_only_handoff
from app.ndt.delivery_goals import GoalResult, assemble_goals, final_summary_goal, ground_clauses, local_answer_component, shared_goal_table
from app.ndt.document_acceptance import DOCUMENT_BLOCK as _DOCUMENT_BLOCK
from app.ndt.document_acceptance import document_row_issue
from app.ndt.document_previews import DEMO_TABLE_MARKER, DocumentPreviewSources, assemble_preview, bind_report_preview_base, record_preview
from app.ndt.expert_handoff import ExpertHandoff, review_text, verify_review_coverage
from app.ndt.integrations import _public_urls
from app.ndt.json_utils import canonical_json_hash
from app.ndt.model_call import ServerResponse, select_tools
from app.ndt.orchestrator.intake import allowed_text, check_direct_answer
from app.ndt.orchestrator.protocols import FinalDeliveryVerdict, lookup_followup
from app.ndt.plan_handoff import PlanResumeInput
from app.ndt.planning import PlanConflictError, PlanNotFoundError
from app.ndt.repositories import content_hash
from app.ndt.tools import NdtTools
from app.ndt.web_access import WEB_SEARCH_DISABLED_NOTICE


def failed(reason="本轮回答未通过来源或交付核验，不能作为可靠结论。已保留执行记录和资料缺口。"):
    return ModelResponse(result=[AIMessage(content=reason, additional_kwargs={
        "ndt_delivery_failed": True, "delegation_delivery_gated": True})])


async def interrupted_delivery(ctx, response):
    from deerflow.runtime.runs.worker import FinalResponseError

    if ctx.research_run and ctx.research_run.has_active_model_admission():
        await ctx.research_run.settle_current_model_response(response)
    raise FinalResponseError("子任务交付已保留，但最终答复未通过核验。请接续最终回复，已完成工作不会重复执行。")


async def direct_answer(ctx):
    try:
        check_direct_answer(ctx, ctx.goals)
    except ValueError:
        return failed()
    goal = ctx.goals[0]
    if ctx.direct:
        _, answer = ctx.direct
    else:
        request = select_tools(ctx.request, tools=[], tool_choice=None, messages=[ctx.request.messages[ctx.user_index],
            HumanMessage(name="direct_answer", content="已核对本轮只需普通问答。直接用纯文本回答，不调用工具，不声明操作结果或专业结论。")])
        result = await ctx.invoke(request)
        if isinstance(result, ServerResponse):
            return result
        ctx.message = result.result[-1]
        answer = ctx.message.text
        if ctx.message.tool_calls or ctx.message.invalid_tool_calls or not allowed_text(answer):
            return failed()
    record = {"goal_id": goal.id, "task": goal.text, "status": "completed", "answer": answer,
              "source_call_ids": [], "web": False}
    return ModelResponse(result=[AIMessage(content=answer, id=ctx.message.id, usage_metadata=ctx.message.usage_metadata,
        additional_kwargs={"ndt_delivery": {"kind": "general", "goals": [record], "source_call_ids": [], "engineering_approval": False}})])


_DOCUMENT_LABELS = {"plan": "方案", "report": "报告"}
_SAVED_STATUS = "已保存"
_VERSION_GAP = "本轮未核实所问成果的具体版本。"


def _document_status(answer, versions, heads, question, document_subject):
    """Render a document revision only from a unique cited version of the named artifact."""
    refs = {ref["deliverable_id"]: ref for _, ref in versions if ref.get("deliverable_id") and ref.get("version_id")
            and ref.get("deliverable_kind") in _DOCUMENT_LABELS}
    if versions and not refs:
        raise ValueError("A document status requires an immutable version receipt")
    # Version identifiers are scoped to their field. A project registration revision
    # is independent of a report or plan mentioned elsewhere in the answer.
    for line in answer.replace("。", "\n").splitlines():
        if line.lstrip().startswith(_SAVED_STATUS) and not refs:
            return _VERSION_GAP
        label, _, value = line.rpartition("版本")
        if not value.lstrip("号为是vV：: ")[:1].isdecimal():
            label, _, value = line.partition("第")
            if not value.partition("版")[1] or not value.partition("版")[0].strip().isdecimal():
                continue
        kinds = {kind for kind, title in _DOCUMENT_LABELS.items() if title in label}
        if not kinds and not document_subject and not versions:
            continue
        named = {row.deliverable_id for row in heads or () if row.deliverable_id in question or row.title and row.title in question}
        selected = {key: ref for key, ref in refs.items() if ref.get("version") and
                    (not named or key in named) and (not kinds or ref["deliverable_kind"] in kinds)}
        if len(selected) != 1:
            return _VERSION_GAP
        key, ref = next(iter(selected.items()))
        if heads is not None and not any(row.deliverable_id == key and row.revision == ref["version"]
                and row.current_version_id == ref["version_id"] for row in heads):
            return _VERSION_GAP
        return f"《{ref.get('deliverable_title') or key}》{_SAVED_STATUS}{_DOCUMENT_LABELS[ref['deliverable_kind']]}，当前是第{ref['version']}版。"
    return answer


def _ground_document(answer, call_ids, documents, saved_documents, required_kind, question="", project_documents=None,
                     *, document_subject=None):
    """Document bodies, save status and versions come only from matched worker artifacts."""
    originals = defaultdict(set)
    versions = []
    for key in call_ids:
        for kind, bodies in documents.get(key, {}).items():
            originals[kind].update(bodies)
        versions.extend(saved_documents.get(key, ()))
    blocks = [(kind, text.strip()) for kind, text in _DOCUMENT_BLOCK.findall(answer)]
    kinds = {match[0] for match in blocks}
    if required_kind:
        kinds.add(required_kind)
    if not kinds:
        return _document_status(answer, versions, project_documents, question, document_subject)
    sections = []
    selected = []
    for kind in sorted(kinds):
        quoted = [body for label, body in blocks if label == kind]
        if quoted and all(body in originals[kind] for body in quoted):
            selected.extend((kind, body) for body in dict.fromkeys(quoted))
        elif len(originals[kind]) == 1:
            selected.append((kind, next(iter(originals[kind]))))
        else:
            raise ValueError("The cited worker must supply one unambiguous document")
    for kind, body in selected:
        block = f':::ndt-document{{kind="{kind}"}}\n{body}\n:::'
        hashes = {content_hash(body), content_hash(block)}
        matched = [ref for op, ref in versions if op in {"draft_create", "draft_update"} and ref.get("version_id") and ref.get("deliverable_id")
                   and ref.get("deliverable_kind") == kind and ref.get("content_hash") in hashes]
        if matched:
            ref = matched[-1]
            status = (f"{_SAVED_STATUS}《{ref.get('deliverable_title') or ref['deliverable_id']}》第{ref['version']}版。"
                      if ref.get("version") else f"{_SAVED_STATUS}{_DOCUMENT_LABELS[kind]}。")
            block = status + "\n" + block
        elif blocks and (kind, body) not in blocks:
            raise ValueError("The submitted document is not the worker's version")
        elif len(selected) > 1 or versions:
            block = "以下为专家交付的草稿，本轮未核实这份正文已写入项目。\n\n" + block
        sections.append(block)
    return "\n\n".join(sections)


def _document_goal_kind(goal, expected_kind=None):
    if expected_kind:
        return expected_kind
    if goal.output in {"plan", "report"} and goal.operation in {None, "preview", "create", "update"}:
        return goal.output


def _document_clause_notes(body, clauses, sources):
    """Render clause review outside the verified Markdown body."""
    if not clauses:
        return body
    if _DOCUMENT_BLOCK.search(body):
        notes = ground_clauses("", clauses, sources)
        return f"{body}\n\n{notes}" if notes else body
    return ground_clauses(body, clauses, sources)


async def _completed_read_only_plan_answer(store, plan_id, revision, *, supplied=None):
    """Collect exact accepted text after a server-bound, read-only plan continuation."""
    try:
        saved = await store.read(plan_id)
        if saved.status != "completed" or saved.revision != revision or not saved.results:
            return None
        resolved = [PlanResumeInput.model_validate(item) for row in saved.results
                    for item in (row.get("handoff") or {}).get("resolved_inputs", ())
                    if item.get("node_id") == row["node_id"] and item.get("source_message_id")]
        if not resolved or supplied is not None and supplied not in resolved:
            return None
        definitions = {node["node_id"]: node for node in saved.nodes}
        bodies = []
        for row in saved.results:
            if row.get("state") != "completed" or not (definition := definitions.get(row["node_id"])) or definition.get("worker") != "temporary":
                return None
            data = row.get("data") or {}
            receipt = data.get("delegation_receipt") or {}
            tools = set((receipt.get("tool_calls") or {}).get("by_name", {})) | set((receipt.get("tool_results") or {}).get("by_name", {}))
            if (data.get("execution_status") != "completed" or data.get("stage_outcome") != "complete"
                    or any(data.get(key) for key in ("knowledge_evidence", "research", "expert_handoff", "report_delivery"))
                    or receipt.get("schema_version") != "ndt-delegation-receipt-v1" or receipt.get("expert") != "temporary"
                    or tools - {*NATIVE_MESSAGES, "read_dependency", "stage_progress"}
                    or delegation_rejection(data, receipt) or not read_only_handoff(data, receipt)):
                return None
            if definition.get("acceptance") == "delivery":
                if (not row.get("answer_sha256") or (row.get("lead_review") or {}).get("answer_sha256") != row["answer_sha256"]
                        or receipt.get("actions")):
                    return None
            elif definition.get("acceptance") == "ndt_action_verified":
                # The unreviewed part is limited to reporting audited project registration.
                if definition.get("required_operations") != ["project"] or not any(
                    action.get("operation") == "project" and action.get("state") == "succeeded" for action in receipt.get("actions", ())
                ):
                    return None
            else:
                return None
            reference = data.get("delivery_ref")
            if not isinstance(reference, dict) or type(reference.get("total_chars")) is not int or not 0 < reference["total_chars"] <= 4000:
                return None
            body = await store.completed_text(saved.plan_id, row["node_id"], reference)
            if len(body) != reference["total_chars"] or content_hash(body) != reference.get("answer_sha256"):
                return None
            # These exact bodies have only read-only project receipts or semantic
            # approval for plain text. None carries a saved document reference.
            if not body or _DOCUMENT_BLOCK.search(body):
                return None
            bodies.append(body)
        answer = "\n\n".join(dict.fromkeys(bodies))
        return answer if len(answer) <= 12000 else None
    except (KeyError, TypeError, ValueError, PlanConflictError, PlanNotFoundError, PermissionError):
        return None


def accepted_research(ctx, rows):
    research = set()
    for row in rows:
        for b in ctx.branches(row.goal_id, completed=True):
            if b["call_id"] in row.source_call_ids:
                descriptor = ctx.dispatches.get(b["call_id"], {}).get("composition") or {}
                research.update(ref["research_id"] for ref in descriptor.get("references", []))
                if b["research"]:
                    research.add(b["research"]["research_id"])
    return sorted(research)


def goal_records(ctx, rows):
    return [{**row.model_dump(), "task": g.text, "web": g.web,
             "expert_handoff_ids": list(dict.fromkeys(b["expert_id"] for b in ctx.branches(g.id, completed=True)
                if b.get("expert_id") and b["call_id"] in row.source_call_ids))}
            for g, row in zip(ctx.goals, rows, strict=True)]


async def reviewed_reply(ctx, message, kind, answer, rows, *, submission=None, previews=None):
    if isinstance(ctx.operations, NdtTools) and (ctx.operations.preview_only or previews):
        # Only a server-accepted body with an unambiguous report-writer receipt can be saved as this preview.
        expected_rows = {goal.id: goal.required_rows for goal in ctx.goals}
        for block in list(_DOCUMENT_BLOCK.finditer(answer)):
            if block[1] != "report":
                continue
            body = block[2].strip()
            bound_rows = [row for row in rows if row.status in {"completed", "partial"} and block.group() in row.answer]
            accepted_calls = {cid for row in bound_rows for cid in row.source_call_ids}
            matches = [(delegation, selection, actions, template)
                       for (cid, _), delegation, selection, actions, template in (previews or {}).get(body, ())
                       if cid in accepted_calls]
            if len(matches) != 1 and ctx.preview_source is None and not DEMO_TABLE_MARKER.search(body):
                continue
            try:
                if len(matches) != 1:
                    raise ValueError("报告缺少唯一、可核验的专家交接。")
                delegation, selection, actions, template = matches[0]
                body, references = await assemble_preview(ctx.operations.sf, owner=ctx.operations.owner,
                    project=ctx.operations.project_id, body=body, selection=selection, actions=actions)
                if template:
                    references["template_source"] = template
                    if template.get("reference"):
                        references["template_reference"] = template["reference"]
                references["base_report"] = await bind_report_preview_base(
                    ctx.operations.datasets.projects, ctx.operations.project_id, ctx.preview_source, actions,
                ) if ctx.preview_source else None
            except ValueError as exc:
                for row in bound_rows:
                    row.answer = row.answer.replace(block.group(), str(exc), 1)
                    row.status, row.source_call_ids = "gap", []
                continue
            accepted = []
            for row in bound_rows:
                if detail := document_row_issue(body, expected_rows[row.goal_id]):
                    row.answer = row.answer.replace(block.group(), detail, 1)
                    row.status, row.source_call_ids = "gap", []
                else:
                    accepted.append(row)
            if accepted:
                preview_id = await record_preview(ctx.operations.sf, owner=ctx.operations.owner,
                    project=ctx.operations.project_id, thread=ctx.operations.thread_id, delegation=delegation,
                    digest=content_hash(body), references=references)
                tagged = f':::ndt-document{{kind="report" preview="{preview_id}"}}\n{body}\n:::'
                for row in accepted:
                    row.answer = row.answer.replace(block.group(), tagged, 1)
        answer = "\n\n".join(dict.fromkeys(row.answer for row in rows))
    if submission is not None and ctx.control is not None and ctx.control.result_refs is not None:
        from app.ndt.contract_delivery import commit_result_review
        await commit_result_review(ctx.control, submission, rows, ctx.goals)
    return ModelResponse(result=[message.model_copy(update={"content": answer,
        "tool_calls": [], "invalid_tool_calls": [], "additional_kwargs": {
            **{k: v for k, v in message.additional_kwargs.items() if k not in {"tool_calls", "function_call"}},
            **({"web_search_disabled": True} if not ctx.web_search_enabled and any(g.web for g in ctx.goals) else {}),
            "ndt_delivery": {"kind": kind, "source_call_ids": list(dict.fromkeys(
                key for row in rows for key in row.source_call_ids)), "research_ids": accepted_research(ctx, rows),
                "goals": goal_records(ctx, rows), "engineering_approval": False}}})])


def branch_value(branch, messages):
    """Follow the pinned message and verify the digest before reading any evidence."""
    original = messages.get((branch["message_id"], branch["call_id"]))
    if not original or original.tool_call_id != branch["call_id"] or canonical_json_hash(original.content) != branch["digest"]:
        raise ValueError("Verified tool output has changed")
    data = json.loads(original.content)["data"]
    if branch["node_id"] is not None:
        data = next((n["data"] for n in data["nodes"] if n["node_id"] == branch["node_id"]), {})
    return data


async def _accepted_summary(ctx, rows=None):
    """Use the sole final worker's original only when the complete read-only plan has been signed off."""
    if ctx.coordination_version != 1 or not (summary := final_summary_goal(ctx.goals)):
        return None
    key = next(reversed(ctx.delegated_calls), None)
    if key not in ctx.bound_calls or key in ctx.takeovers or ctx.queue or ctx.report_rows:
        return None
    action = action_of(ctx.delegated_calls[key])
    if rows is None and not action.get("reviewed_nodes"):
        return None
    if rows is not None and any(r.status != "completed" or r.source_call_ids != [key] for r in rows):
        return None
    branches = {b["node_id"]: b for b in ctx.branches(completed=True) if b["call_id"] == key}
    if set(branches) != {g.id for g in ctx.goals}:
        return None
    messages = {(m.id, m.tool_call_id): m for m in ctx.turn if isinstance(m, ToolMessage)}
    message = messages.get((branches[summary.id]["message_id"], key))
    if not message or {(b["message_id"], b["digest"]) for b in branches.values()} != {(message.id, canonical_json_hash(message.content))}:
        return None
    plan = json.loads(message.content)["data"]
    plan_id = plan.get("plan_id")
    initial = (ctx.progress or {}).get("plans", {}).get(plan_id)
    if (initial not in ctx.intake_ids or initial not in ctx.bound_calls
            or key != initial and action.get("resume_plan_id") != plan_id
            or plan.get("status") != "completed" or not plan.get("ready_for_delivery")
            or plan.get("coordination_version") != 1 or len(plan["nodes"]) != len(ctx.goals)):
        return None
    definitions = {n["node_id"]: n for n in action_of(ctx.delegated_calls[initial])["nodes"]}
    nodes = {n["node_id"]: n for n in plan["nodes"]}
    verified = []
    for goal in ctx.goals:
        definition = definitions.get(goal.id, {})
        node = nodes.get(goal.id, {})
        data = node.get("data") or {}
        digest = node.get("answer_sha256")
        if (definition.get("user_goal_ids") != [goal.id] or set(definition.get("required_dependency_reads", ())) != set(goal.depends_on)
                or node.get("worker") != "temporary" or node.get("state") != "completed" or not digest
                or digest != (node.get("lead_review") or {}).get("answer_sha256")
                or data.get("stage_outcome") != "complete" or not read_only_handoff(data, data.get("delegation_receipt") or {})
                or any(data.get(k) for k in ("knowledge_evidence", "research", "expert_handoff", "report_delivery"))):
            return None
        body = data.get("answer")
        if data.get("answer_truncated") and data.get("delivery_ref") and ctx.plan_store:
            try:
                body = await ctx.plan_store.completed_text(plan_id, goal.id, data["delivery_ref"])
            except (PlanConflictError, PlanNotFoundError, PermissionError, ValueError):
                return None
        if not isinstance(body, str) or not body.strip() or content_hash(body) != digest or _DOCUMENT_BLOCK.search(body):
            return None
        verified.append(GoalResult.model_construct(goal_id=goal.id, answer=body, source_call_ids=[key]))
    return next(r.answer for r in verified if r.goal_id == summary.id), verified


def _public_answer(ctx, g, branch, answer):
    run, ref = ctx.research_run, branch["research"]
    if g.need == "unclassified":
        # Preserve the lead's cited summary only for a single unscoped
        # handoff whose complete set of reviewed sources is still available.
        status, _ = run.reviewed_handoff(ref)
        if len(ctx.goals) != 1 or status != "complete":
            raise ValueError("A complete, reviewed batch is required")
        task = run.tasks[ref["research_id"]]
        if task.goal_review_scope:
            raise ValueError("Scoped research requires its matching goal")
        facts = [d for d in task.reviewed_decisions()
                 if d["verdict"] == "supported" and d.get("contribution") != "source_scope"]
        if not facts:
            raise ValueError("Missing reviewed statements")
        if (not ctx.action_available and allowed_text(answer) and (cited := _public_urls(answer))
                and cited == {d["url"] for d in facts} and len(list(ctx.branches(g.id, completed=True))) == 1):
            # A linked replay cannot add a value absent from both the original
            # question and the reviewed excerpts. Check links independently.
            summary = answer
            for url in cited:
                summary = summary.replace(url, "")
            evidence = "\n".join([g.text, *(d["statement"] + "\n" + d["quote"] for d in facts)])
            numbers = r"\d+(?:[.,]\d+)*"
            if set(re.findall(numbers, summary)) <= set(re.findall(numbers, evidence)):
                return answer, False
        return "\n".join(dict.fromkeys(d["statement"] for d in facts)), False
    from app.ndt.orchestrator.review import _research_scope

    goals = [x.id for x in ctx.goals if (x.web or x.need == "standard") and any(b["research"] == ref for b in ctx.branches(x.id))]
    gaps = {}
    _, facts = _research_scope(ctx, ref, goals, gaps)
    rows = [f for f in facts if f["goal_id"] == g.id]
    if not rows:
        raise ValueError("Missing reviewed web evidence")
    lines = [f"{f['statement']} 原文「{f['quote']}」[来源]({url_quote(f['url'], safe=':/?&=%#')})" for f in rows]
    if g.id in gaps:
        lines.append(gaps[g.id])
    return "\n".join(dict.fromkeys(lines)), g.id in gaps or any(f.get("status") == "partial" for f in rows)


def _ground(ctx, messages, previews, incomplete, heads, g, answer, ids):
    documents, versions = defaultdict(lambda: defaultdict(set)), defaultdict(list)
    sources, public, reviews, publications = [], [], [], []
    for b in ctx.branches(g.id, completed=True):
        key = b["call_id"]
        if key not in ids:
            continue
        data = branch_value(b, messages)
        receipt = data.get("delegation_receipt") or {}
        actions = receipt.get("actions", [])
        if b["research"] and (g.web or g.need in {"standard", "unclassified"}):
            text, partial = _public_answer(ctx, g, b, answer)
            public.append(text)
            if partial:
                incomplete.add(g.id)
        packet = data.get("knowledge_evidence") or {}
        sources.extend(packet.get("sources", []))
        if packet.get("status") == "paged":
            for page in b.get("pages", []):
                page_message = messages.get((page["id"], page["call_id"]))
                if not page_message or canonical_json_hash(page_message.content) != page["digest"]:
                    raise ValueError("Evidence page changed")
                sources.extend(json.loads(page_message.content)["sources"])
        if b.get("expert_id"):
            handoff = ExpertHandoff.model_validate(data["expert_handoff"])
            quality = verify_review_coverage(handoff.quality_review, handoff.targets, actions)
            if quality:
                reviews.append(review_text(quality, ctx.review_labels))
                if quality.status != "accepted":
                    incomplete.add(g.id)
        for item in actions:
            if item.get("state") == "succeeded" and item.get("operation") == "published_results":
                publications.append((item.get("output_refs") or {}).get("published_result_ids"))
            if item.get("state") == "succeeded" and item.get("operation") in {"draft_read", "draft_create", "draft_update"}:
                ref = item.get("output_refs") or {}
                if digest := b.get("version_hashes", {}).get(ref.get("version_id")):
                    ref["content_hash"] = digest
                versions[key].append((item.get("operation"), ref))
        for kind, body in _DOCUMENT_BLOCK.findall(data.get("answer") or ""):
            documents[key][kind].add(body.strip())
            if kind == "report" and data.get("expert") == "ndt-report-writer" and receipt.get("delegation_id"):
                selection = DocumentPreviewSources.model_validate(data.get("preview_sources", {}))
                previews[body.strip()].append(((key, b["node_id"]), receipt["delegation_id"], selection, actions, data.get("template_selection")))
    if public:
        answer = "\n\n".join(dict.fromkeys(public))
    elif g.web:
        if len(ids) != 1 or not (descriptor := ctx.dispatches.get(ids[0], {}).get("composition")):
            raise ValueError("A public goal requires reviewed evidence")
        ctx.research_run.validate_composition(ctx.task_contract, descriptor)
    kind = _document_goal_kind(g)
    if kind == "report" and not any(d.get(kind) for d in documents.values()) and publications and all(p == [] for p in publications):
        ctx.outcomes[g.id]["gaps"].append("当前项目没有已发布的检测结果。请先将核验后的结果发布至本项目，再生成报告。")
    # Review labels identify the pinned revision inspected by the reviewer,
    # not the current project head. Keep findings separate from save status.
    if any(":::ndt-" in review for review in reviews):
        raise ValueError("Review findings cannot supply document bodies")
    if reviews and not kind:
        answer = ""
    else:
        answer = _ground_document(answer, ids, documents, versions, kind, g.text, heads, document_subject=g.output in _DOCUMENT_LABELS)
        if answer == _VERSION_GAP:
            ctx.outcomes[g.id]["gaps"].append(_VERSION_GAP)
            raise ValueError("Unverified document status cannot accept an original result")
    clauses = ctx.goal_clauses.get(g.id, ())
    if any(not (rows := clause.sources(sources)) or all(clause.missing_location(s) for s in rows) for clause in clauses):
        incomplete.add(g.id)
    body = _document_clause_notes(answer, clauses, sources)
    return "\n\n".join(dict.fromkeys(filter(None, [body, *reviews])))


def review_only_sources(ctx):
    return {b["call_id"] for b in ctx.branches() if b["research"] or b["state"] != "completed"}


async def accept_submission(ctx, verdict, message):
    # Validate the whole submission here, including rows retained from a retry.
    if verdict.kind == "formal_document":
        cited = set(verdict.source_call_ids).union(*(row.source_call_ids for row in verdict.goal_results))
        if cited.intersection(message.additional_kwargs.get("knowledge_partial_call_ids", ())):
            return failed()
        if cited.intersection(review_only_sources(ctx)):
            raise ValueError("A partial or research-only receipt cannot authorize a document")
    if not verdict.goal_results and len(ctx.goals) == 1 and verdict.answer:
        verdict.goal_results = [GoalResult(goal_id=ctx.goals[0].id, answer=verdict.answer, source_call_ids=verdict.source_call_ids)]
    references = {b["call_id"]: b["result_ref"] for b in ctx.branches(completed=True) if b["result_ref"]}
    submitted = [row.goal_id for row in verdict.goal_results]
    if len(set(submitted)) != len(submitted) or not set(submitted) <= {goal.id for goal in ctx.goals}:
        raise ValueError("Each registered goal can be submitted only once")
    for call_id in references:
        if not (descriptor := ctx.dispatches.get(call_id, {}).get("composition")):
            continue
        citations = [row for row in verdict.goal_results if call_id in row.source_call_ids and row.status == "completed"]
        if not citations:
            continue
        if {r.goal_id for r in citations} != set(descriptor["goal_ids"]):
            raise ValueError("Review the complete assignment together")
        sources = {b["call_id"] for b in ctx.branches(completed=True) if b["research"] and
                   any(ref["research_id"] == b["research"]["research_id"] and ref["batch"] == b["research"]["batch"]
                       for ref in descriptor["references"])}
        for row in citations:
            if set(row.source_call_ids) - {call_id} - sources or not row.result_ref or row.result_ref.model_dump() != references[call_id]:
                raise ValueError("Composition requires its exact bound result")
            row.source_call_ids = [call_id]
    if references or any(r.result_ref for r in verdict.goal_results):
        if not ctx.control or not ctx.control.result_refs:
            raise ValueError("No authorized result store")
        verdict = await resolve_result_review(ctx.control, verdict, references, ctx.goals)
    bindings = {g.id: {b["call_id"]: b for b in ctx.branches(g.id, completed=True)} for g in ctx.goals}
    messages = {(m.id, m.tool_call_id): m for m in ctx.request.state["messages"] if isinstance(m, ToolMessage)}
    handoffs = [ExpertHandoff.model_validate(branch_value(b, messages)["expert_handoff"])
                for b in ctx.branches(completed=True) if b["expert_id"]]
    ctx.review_labels = await ctx.operations.quality_dataset_labels(handoffs) if handoffs and isinstance(ctx.operations, NdtTools) else {}
    previews = defaultdict(list)
    incomplete = set()
    heads = None
    for branch in ctx.branches(completed=True):
        data = branch_value(branch, messages)
        packet = data.get("knowledge_evidence") or {}
        if packet.get("handoff_id") and ctx.knowledge_handoffs:
            import asyncio
            if not await asyncio.to_thread(ctx.knowledge_handoffs.verify_complete, packet):
                raise ValueError("Knowledge evidence review is incomplete")
        for action in data.get("delegation_receipt", {}).get("actions", []):
            if not isinstance(ctx.operations, NdtTools) or action.get("state") != "succeeded":
                continue
            ref = action.get("output_refs") or {}
            if action.get("operation") == "draft_read" and ref.get("version_id") and heads is None:
                heads = await ctx.operations.datasets.projects.list_deliverable_heads(ctx.operations.project_id)
            if (action.get("operation") in {"draft_create", "draft_update"}
                    and ref.get("deliverable_id") and ref.get("version_id") and not ref.get("content_hash")):
                version = await ctx.operations.datasets.projects.get_deliverable_version(ref["deliverable_id"], ref["version_id"])
                if version.project_id == ctx.operations.project_id:
                    branch.setdefault("version_hashes", {})[ref["version_id"]] = version.content_hash
    _, rows = assemble_goals(ctx.goals, verdict, bindings, web_enabled=ctx.web_search_enabled,
        web_notice=WEB_SEARCH_DISABLED_NOTICE, ground=lambda g, text, ids: _ground(ctx, messages, previews, incomplete, heads, g, text, ids))
    rows = [ctx.report_rows.get(row.goal_id, row) for row in rows]
    for row in rows:
        if row.goal_id in ctx.report_rows:
            continue
        if row.status == "completed" and (row.goal_id in incomplete or any(b["node_id"] and b["state"] != "completed"
                and b["call_id"] in row.source_call_ids for b in ctx.branches(row.goal_id))):
            row.status = "partial"
        if row.status == "gap" and ctx.goal_clauses.get(row.goal_id):
            row.answer = ground_clauses("", ctx.goal_clauses[row.goal_id], [])
        if row.status == "gap" and (gaps := ctx.outcomes.get(row.goal_id, {}).get("gaps")):
            row.answer = "\n".join(dict.fromkeys(gaps))
    if order := lookup_followup(ctx, verdict, rows):
        return order
    if all(r.status == "gap" and not ctx.outcomes.get(r.goal_id, {}).get("gaps") for r in rows) and any(r.status != "gap" for r in verdict.goal_results):
        raise ValueError("No valid goal receipts")
    for binding in ctx.dispatches.values():
        if descriptor := binding.get("composition"):
            for row in rows:
                if row.goal_id in descriptor["goal_ids"] and row.status == "gap":
                    row.answer = "完整答复尚未通过复核，已保留核验资料和待修订正文。"
    if approved_summary := await _accepted_summary(ctx, rows):
        answer, rows = approved_summary
    else:
        bodies = list(dict.fromkeys(r.answer for r in rows))
        answer = bodies[0] if len(bodies) == 1 else shared_goal_table(ctx.goals, rows) or "\n\n".join(bodies)
    return await reviewed_reply(ctx, message, verdict.kind, answer, rows, submission=verdict, previews=previews)


async def delivery(ctx):
    if approved_summary := await _accepted_summary(ctx):
        return await reviewed_reply(ctx, AIMessage(content=""), "professional", *approved_summary)
    references = {b["call_id"]: b["result_ref"] for b in ctx.branches(completed=True) if b["result_ref"]}
    tools = [ctx.delivery_tool]
    context = [{"goal_id": g.id, "task": g.text, "source_call_ids": list(dict.fromkeys(
        b["call_id"] for b in ctx.branches(g.id, completed=True)))} for g in ctx.goals if g.id not in ctx.report_rows]
    approved = {b["call_id"] for b in ctx.branches(completed=True)}
    professional_only = review_only_sources(ctx)
    eligible = {"formal_document": sorted(approved - professional_only), "professional": sorted(approved)}
    instructions = ("仅用交付工具核对原问题。按目标提交 goal_results，未完成或缺依据填 gap。不得把摘要当正文，不得声明未验证的保存。\n"
                    + "source_call_ids 只使用对应目标下列编号，不能填写工具返回的 action_id。\n"
                    + json.dumps(eligible, ensure_ascii=False) + "\n"
                    + json.dumps(context, ensure_ascii=False))
    messages = list(ctx.request.messages)
    closing = bool(ctx.approval_middleware and (ctx.control.state.get("delivery_only") or not ctx.approval_middleware.can_additional_model_call()))
    if references and ctx.control is not None and ctx.control.result_refs:
        if not closing and not ctx.review_retry:
            tools.append(ctx.control.result_refs.reader_tool())
        messages.append(HumanMessage(name="result_review", content=await result_review_context(ctx.control, references, ctx.goals)))
    shared_output = set.intersection(*({text for kind, text in g.delivery_requirements if kind == "output"} for g in ctx.goals))
    revision = (not closing and not ctx.review_retry and ctx.action_available and ctx.bound_calls
                and (references or len(ctx.goals) > 1 and not shared_output) and local_answer_component(ctx.goals)
                and any(b["call_id"] in ctx.bound_calls for b in ctx.branches(completed=True)))
    if revision:
        tools.extend(t for t in ctx.request.tools if getattr(t, "name", None) in {"delegate_temporary", "ndt_action"})
        instructions += "\n仅当原文确需修订时，允许原临时执行者使用相同工具修订该目标一次。"
    if ctx.review_retry:
        instructions += "\n上次引用或交付未通过核验，请只使用本轮已完成的来源编号。"
    request = select_tools(ctx.request, tools=tools, tool_choice=tools[0].name if len(tools) == 1 else "required",
                           messages=[*messages, HumanMessage(name="delivery_review", content=instructions)])
    response = await ctx.invoke(request)
    if isinstance(response, ServerResponse):
        return response
    msg = response.result[-1]
    if revision and msg.tool_calls and not msg.invalid_tool_calls and all(c["name"] in {"delegate_temporary", "ndt_action"} for c in msg.tool_calls):
        from app.ndt.orchestrator.dispatch import accept_dispatch
        ctx.message, ctx.response = msg, response
        return await accept_dispatch(ctx, revisions_only=True)
    if not msg.invalid_tool_calls and len(msg.tool_calls) == 1:
        call, = msg.tool_calls
        if call["name"] == "read_result" and references and not closing:
            return ModelResponse(result=[msg.model_copy(update={"content": ""})])
        if call["name"] == ctx.delivery_tool.name:
            try:
                verdict = FinalDeliveryVerdict.model_validate(call["args"])
                if len(ctx.goals) == 1 and ctx.goals[0].constraints.get("formal_document"):
                    verdict.kind = "formal_document"
                if any(r.status != "completed" and r.review_note and any(key in references and
                       ctx.dispatches.get(key, {}).get("composition") for key in r.source_call_ids) for r in verdict.goal_results):
                    from app.ndt.orchestrator.dispatch import dispatch_composition
                    if order := await dispatch_composition(ctx, correction=True):
                        return order
                    return await accept_submission(ctx, FinalDeliveryVerdict(kind="professional"), msg)
                if isinstance(ctx.review_retry, dict) and "accepted" in ctx.review_retry:
                    prior = FinalDeliveryVerdict.model_validate(ctx.review_retry["accepted"])
                    verdict.goal_results = prior.goal_results + [r for r in verdict.goal_results
                        if r.goal_id not in {saved.goal_id for saved in prior.goal_results}]
                if any(binding.get("composition") for binding in ctx.dispatches.values()):
                    for row in verdict.goal_results:
                        for key in row.source_call_ids:
                            descriptor = ctx.dispatches.get(key, {}).get("composition")
                            if descriptor and not set(descriptor["goal_ids"]) <= {r.goal_id for r in verdict.goal_results if r.status == "completed" and key in r.source_call_ids}:
                                return await accept_submission(ctx, FinalDeliveryVerdict(kind="professional"), msg)
                if not ctx.review_retry and len(ctx.goals) > 1 and verdict.goal_results:
                    covered = set(ctx.report_rows) | {row.goal_id for row in verdict.goal_results}
                    for key in ctx.bound_calls:
                        covered.update((ctx.dispatches[key].get("lookup") or {}).get("completed", {}))
                    if any(g.id not in covered and any(ctx.branches(g.id, completed=True)) for g in ctx.goals):
                        return ctx.retry("review", msg, {"accepted": verdict.model_dump()})
                return await accept_submission(ctx, verdict, msg)
            except (ValueError, PermissionError):
                if ctx.report_rows:
                    return await accept_submission(ctx, FinalDeliveryVerdict(kind="professional"), msg)
                if getattr(ctx.operations, "preview_only", False) is True:
                    return failed("正文预览的交付引用尚未通过核验，已保留读取记录。请重新生成预览。")
                if not approved:
                    return failed()
                if len(ctx.goals) == 1 and not references:
                    await interrupted_delivery(ctx, response)
    if isinstance(ctx.review_retry, dict) and "accepted" in ctx.review_retry:
        return await accept_submission(ctx, FinalDeliveryVerdict.model_validate(ctx.review_retry["accepted"]), msg)
    if any(ctx.branches(completed=True)) and (ctx.review_retry or not msg.tool_calls and len(ctx.goals) == 1 and not references):
        await interrupted_delivery(ctx, response)
    if not ctx.review_retry and (not ctx.approval_middleware or ctx.approval_middleware.can_additional_model_call()):
        return ctx.retry("review", msg, {"reason": "请按目标逐一核对交付与本轮回执。"})
    return failed()
