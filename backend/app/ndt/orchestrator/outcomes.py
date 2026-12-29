from urllib.parse import quote as url_quote

from langchain.agents.middleware.types import ModelResponse

from app.ndt.delivery_goals import assemble_goals, ground_clauses, shared_goal_table
from app.ndt.document_acceptance import DOCUMENT_BLOCK as _DOCUMENT_BLOCK
from app.ndt.document_acceptance import document_row_issue
from app.ndt.document_previews import DEMO_TABLE_MARKER, assemble_preview, bind_report_preview_base, record_preview
from app.ndt.expert_handoff import review_text
from app.ndt.orchestrator.documents import _DOCUMENT_CLAIM, _DOCUMENT_VERSION_CLAIM, _SAVED_DOCUMENT, _VERSION_GAP, _document_clause_notes, _document_goal_kind, _ground_document
from app.ndt.repositories import content_hash
from app.ndt.tools import NdtTools
from app.ndt.web_access import WEB_SEARCH_DISABLED_NOTICE


def ground(ctx, goal, body, ids, branches):
    scoped = [(key, node) for key, node in branches if key in ids]
    kind = _document_goal_kind(goal, ctx.expected_kind if len(ctx.goals) == 1 else None)
    body = _ground_document(body, scoped, ctx.receipts.documents, ctx.receipts.saved_documents, kind, goal.text, ctx.project_documents,
                            document_subject=goal.output in {"plan", "report"} if goal.output else None)
    return _document_clause_notes(body, ctx.goal_clauses.get(goal.id, ()),
                                  [row for key in scoped for row in ctx.receipts.clause_sources.get(key, ())])


def bind_composition_citations(ctx, row):
    if row.status != "completed" or row.result_ref is None:
        return row
    cited = set(row.source_call_ids)
    composers = cited.intersection(ctx.valid_compositions)
    if len(composers) != 1:
        return row
    key, = composers
    if row.result_ref.model_dump() != ctx.receipts.result_references.get(key):
        return row
    # The composer already carries these exact verified research receipts.
    # Canonicalize a reference to its whole body plus its source receipts.
    references = ctx.valid_compositions[key]["references"]
    supporting_calls = {call for (call, _), reference in ctx.receipts.composition_sources.items() if reference in references}
    if cited - {key} <= supporting_calls:
        return row.model_copy(update={"source_call_ids": [key]})
    return row


def finish_goals(ctx, selected, candidate, branches):
    bindings, nodes = {}, {}
    for gid, key, node, value in branches:
        bindings.setdefault(gid, {}).setdefault(key, []).append(value)
        nodes.setdefault(gid, set()).add((key, node))
    _, rows = assemble_goals(selected, candidate, bindings, web_enabled=ctx.lead.web_search_enabled,
                                web_notice=WEB_SEARCH_DISABLED_NOTICE,
                                ground=lambda g, text, ids: ground(ctx, g, text, ids, nodes.get(g.id, ())))
    for g, row in zip(selected, rows, strict=True):
        if row.answer == _VERSION_GAP:
            row.status, row.source_call_ids = "gap", []
            continue
        kind = _document_goal_kind(g, ctx.expected_kind if len(ctx.goals) == 1 else None)
        proofs = [(key, fact) for key, node in sorted(nodes.get(g.id, ()), key=lambda pair: (pair[0], pair[1] or ""))
                  for fact in ctx.receipts.goal_evidence.get((g.id, key, node), ())]
        if (row.status == "completed" and row.result_ref is not None and row.source_call_ids
                and all(key in ctx.valid_compositions for key in row.source_call_ids)):
            required = {gid for key in row.source_call_ids for gid in ctx.valid_compositions[key]["goal_ids"]}
            accepted = {item.goal_id for item in candidate.goal_results if item.status == "completed"
                        and item.result_ref == row.result_ref and item.source_call_ids == row.source_call_ids}
            if required <= accepted:
                for key in row.source_call_ids:
                    ctx.lead.research_run.validate_composition(ctx.task_contract, ctx.composition_marks[key])
                continue
        if proofs and not kind and not _DOCUMENT_BLOCK.search(row.answer):
            row.answer = "\n".join(dict.fromkeys(f"{f['statement']} 原文「{f['quote']}」"
                f"[来源]({url_quote(f['url'], safe=':/?&=%#')})" for _, f in proofs))
            row.source_call_ids = list(dict.fromkeys(key for key, _ in proofs))
            row.status = ("completed" if any(f["status"] == "completed" for _, f in proofs) else "partial")
            if ctx.task_contract is not None and g.id in ctx.composition_required:
                row.status = "partial"
            if g.id in ctx.standard_web_goals and row.status == "partial":
                row.answer += "\n\n所问标准的完整条款或适用条件仍待核验。"
            continue
        clauses = ctx.goal_clauses.get(g.id, ())
        if row.status == "gap":
            if detail := ctx.receipts.standard_gaps.get(g.id):
                row.answer = detail
            elif detail := ctx.receipts.document_gaps.get(g.id):
                row.answer = f"{g.text}\n\n{detail}"
            elif detail := ctx.receipts.plan_gaps.get(g.id):
                row.answer = f"{g.text}\n\n{detail}"
            elif detail := ctx.receipts.capability_gaps.get(g.id):
                row.answer = detail
            elif not ctx.no_questions and (questions := ctx.receipts.direct_input_gaps.get(g.id)):
                row.answer = f"{g.text}\n\n本轮仍缺必要输入：{'；'.join(questions)}"
            elif clauses and not kind and not g.web and g.need != "unavailable":
                row.answer = ground_clauses("", clauses, [])
            elif g.web and ctx.lead.web_search_enabled:
                subject = g.text.partition("。")[0].strip("，。 ")
                diagnostic = ctx.receipts.reviewed_web_gaps.get(g.id) or ctx.receipts.web_diagnostics.get(g.id) or "该项网页查询尚未取得可核验结果。"
                row.answer = f"{subject}：{diagnostic}" if len(selected) > 1 else diagnostic
            continue
        scoped = [b for b in nodes.get(g.id, ()) if b[0] in row.source_call_ids]
        if (row.status == "completed" and (g.output, g.operation) == ("answer", "read")
                and (checklist_text := next((ctx.receipts.analysis_checklists[key] for key in row.source_call_ids
                                            if key in ctx.receipts.analysis_checklists), None))):
            row.answer = checklist_text
        bodies = [body.strip() for block_kind, body in _DOCUMENT_BLOCK.findall(row.answer) if block_kind == kind]
        issue = next((detail for body in bodies
                      if not (kind == "report" and DEMO_TABLE_MARKER.search(body)
                              and any(entry[0] in scoped for entry in ctx.receipts.preview_branches.get(body, ())))
                      and (detail := document_row_issue(body, g.required_rows))), None)
        if kind and (not bodies or issue):
            row.status, row.source_call_ids = "gap", []
            row.answer = f"{g.text}\n\n{issue}" if issue else g.gap
            if issue:
                ctx.receipts.document_gaps[g.id] = issue
            continue
        write_operation = {"create": "draft_create", "update": "draft_update"}.get(g.operation)
        if kind and write_operation:
            writes = [ref for branch in scoped for op, ref in ctx.receipts.saved_documents.get(branch, ())
                      if op == write_operation and ref["deliverable_kind"] == kind
                      and ref.get("content_hash") == content_hash(bodies[0])]
            if not writes or len(bodies) != 1:
                row.status = "partial"
                row.answer = f"已核验草稿正文，尚未核实该版本已保存。\n\n{row.answer}"
        if g.output == "analysis" and g.operation in {"compute", "publish"}:
            handoffs = [ctx.receipts.expert_handoffs.get((g.id, key, node)) for key, node in scoped]
            results = [target for handoff in handoffs if handoff for target in handoff.targets]
            if g.operation == "compute":
                accepted = any(t.kind == "demo_result" or (t.kind == "analysis" and t.result_id and t.output_sha256)
                               for t in results)
            else:
                accepted = any(t.kind == "analysis" and t.published_result_id for t in results)
            if not accepted:
                row.status, row.source_call_ids, row.answer = "gap", [], g.gap
                continue
        if clauses:
            sources = [src for key in scoped for src in ctx.receipts.clause_sources.get(key, ())]
            coverage = [(target, target.sources(sources)) for target in clauses]
            if not any(matches for _, matches in coverage):
                row.status = "partial" if bodies else "gap"
            elif any(not matches or any(target.missing_location(src) for src in matches) for target, matches in coverage):
                row.status = "partial"
        if any(b in ctx.receipts.partial_web_goals.get(g.id, {}) for b in scoped):
            row.status = "partial"
    # Keep the evidence for every branch, but publish the exact reviewed
    # summary when the user requested one formatted final answer.
    if ctx.summary_goal and selected == ctx.goals:
        for key, originals in ctx.receipts.reviewed_plan_bodies.items():
            if all(row.status == "completed" and row.source_call_ids == [key] and row.goal_id in originals
                   and row.result_ref is None for row in rows):
                summary = next(row for row in rows if row.goal_id == ctx.summary_goal.id)
                body = originals[summary.goal_id]
                if not any(pattern.search(body) for pattern in (
                        _DOCUMENT_BLOCK, _DOCUMENT_CLAIM, _SAVED_DOCUMENT, _DOCUMENT_VERSION_CLAIM)):
                    summary.answer = body
                    return body, rows
    composed_body = any(row.result_ref is not None and row.status == "completed"
        and any(key in ctx.valid_compositions for key in row.source_call_ids) for row in rows)
    answer = (None if composed_body else shared_goal_table(selected, rows)) or "\n\n".join(
        dict.fromkeys(row.answer for row in rows))
    if any(row.goal_id in ctx.composition_required and row.status == "partial" for row in rows):
        answer = "网页研究的完整答复尚未通过复核。以下仅列出已核实的内容和当前进展。\n\n" + answer
    return answer, rows


def accepted_research(ctx, rows):
    return sorted({ref for row in rows for key in row.source_call_ids for ref in ctx.receipts.research_by_goal_call.get((row.goal_id, key), ())})


def goal_records(ctx, rows):
    return [{**row.model_dump(), "task": g.text, "web": g.web or g.id in ctx.standard_web_goals,
             "expert_handoff_ids": list(dict.fromkeys(h.delegation_id for (gid, key, _), h in ctx.receipts.expert_handoffs.items()
                 if gid == g.id and key in row.source_call_ids))}
            for g, row in zip(ctx.goals, rows, strict=True)]


def apply_quality(ctx, rows, preserved=()):
    for row in rows:
        if row.goal_id in ctx.receipts.unsettled_goals:
            continue
        reviews = [(key, h.quality_review) for (gid, key, node), h in ctx.receipts.expert_handoffs.items()
                   if gid == row.goal_id and h.quality_review and (key, node) not in ctx.receipts.unavailable_reviews
                   and (key not in ctx.receipts.evidence_review_calls or ctx.receipts.evidence_reviewed)
                   and (not h.research_id or h.research_id in ctx.receipts.research_by_goal_call.get((gid, key), ()))]
        if not reviews:
            continue
        scoped = {(key, node) for gid, key, node, _ in ctx.receipts.goal_branches if gid == row.goal_id}
        writes = [ref for branch in scoped for op, ref in ctx.receipts.saved_documents.get(branch, ()) if op in {"draft_create", "draft_update"}]
        releases = [f"已保存《{ref.get('deliverable_title') or ref['deliverable_id']}》第{ref['version']}版。"
                    for ref in writes if ref.get("version")]
        originals = [block.group() for block in _DOCUMENT_BLOCK.finditer(row.answer)]
        goal = next(g for g in ctx.goals if g.id == row.goal_id)
        has_required_document = bool(_document_goal_kind(goal, ctx.expected_kind if len(ctx.goals) == 1 else None))
        material = [row.answer] if row.goal_id in preserved or has_required_document else [*releases, *originals]
        row.answer = "\n\n".join(dict.fromkeys([*material, *(review_text(r, ctx.review_labels) for _, r in reviews)]))
        row.source_call_ids = list(dict.fromkeys([*row.source_call_ids, *(key for key, _ in reviews)]))
        if has_required_document and row.status != "completed":
            continue
        if row.goal_id not in preserved or row.status == "completed":
            row.status = "completed" if all(r.status == "accepted" for _, r in reviews) else "partial"


async def reviewed_reply(ctx, message, kind, answer, rows, *, submission=None):
    if any(h.quality_review for h in ctx.receipts.expert_handoffs.values()):
        apply_quality(ctx, rows)
        answer = "\n\n".join(dict.fromkeys(row.answer for row in rows))
    if isinstance(ctx.lead.operations, NdtTools) and (ctx.lead.operations.preview_only or ctx.receipts.preview_branches):
        # Only a server-accepted body with an unambiguous report-writer receipt can be saved as this preview.
        expected_rows = {goal.id: goal.required_rows for goal in ctx.goals}
        for block in list(_DOCUMENT_BLOCK.finditer(answer)):
            if block[1] != "report":
                continue
            body = block[2].strip()
            bound_rows = [row for row in rows if row.status in {"completed", "partial"} and block.group() in row.answer]
            accepted_calls = {cid for row in bound_rows for cid in row.source_call_ids}
            matches = [(delegation, selection, actions, template)
                       for (cid, _), delegation, selection, actions, template in ctx.receipts.preview_branches.get(body, ())
                       if cid in accepted_calls]
            if len(matches) != 1 and ctx.lead.preview_source is None and not DEMO_TABLE_MARKER.search(body):
                continue
            try:
                if len(matches) != 1:
                    raise ValueError("报告缺少唯一、可核验的专家交接。")
                delegation, selection, actions, template = matches[0]
                body, references = await assemble_preview(ctx.lead.operations.sf, owner=ctx.lead.operations.owner,
                    project=ctx.lead.operations.project_id, body=body, selection=selection, actions=actions)
                if template:
                    references["template_source"] = template
                    if template.get("reference"):
                        references["template_reference"] = template["reference"]
                references["base_report"] = await bind_report_preview_base(
                    ctx.lead.operations.datasets.projects, ctx.lead.operations.project_id, ctx.lead.preview_source, actions,
                ) if ctx.lead.preview_source else None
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
                preview_id = await record_preview(ctx.lead.operations.sf, owner=ctx.lead.operations.owner,
                    project=ctx.lead.operations.project_id, thread=ctx.lead.operations.thread_id, delegation=delegation,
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
            "ndt_delivery": {"kind": kind, "source_call_ids": list(dict.fromkeys(
                key for row in rows for key in row.source_call_ids)), "research_ids": accepted_research(ctx, rows),
                "goals": goal_records(ctx, rows), "engineering_approval": False}}})])
