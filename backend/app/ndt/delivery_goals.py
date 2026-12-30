"""Bind authored goals to their original spans, dependencies and delivery requirements."""

import json
import re
from dataclasses import replace

from app.ndt.goal_clauses import ClauseGoal, StandardCandidateGroup, clause_goals, ground_clauses, normalize_clause_number, public_clause_reads, standard_candidate_group
from app.ndt.goal_dispatch import _document_delivery, bind_dispatch, final_summary_goal, independent_answer_plan, local_answer_component, project_read_ceiling, project_read_operations
from app.ndt.goal_scope import (
    _DOCUMENT_OUTPUTS,
    _INDEPENDENT_WORKER_QUOTES,
    _OPERATIONS_BY_OUTPUT,
    _PLAN_ID,
    _QUOTED,
    USER_SUPPLEMENT,
    CatalogField,
    CatalogFieldRequest,
    GoalOperation,
    GoalOutput,
    RouteRole,
    _has_scope,
    catalog_record_identifier,
    catalog_record_identifies,
    local_sources_only,
    operation_prohibition,
    plan_worker_task,
    quoted_catalog_fields,
    samr_detail_heading_fields,
    shared_catalog_context,
    standard_catalog_fields,
    takeover_reference,
    worker_scope,
)
from app.ndt.goal_tables import _sole_answer_table, metadata_display_allowed, shared_goal_table, shared_table_requirements, summary_format_issue
from app.ndt.goal_types import CurrentRoute, CurrentRouteGoal, DeliveryRequirement, DeliveryTarget, GoalResult, RouteGoal, RouteModifier, UserGoal

__all__ = [
    "CatalogField", "CatalogFieldRequest", "ClauseGoal", "CurrentRoute", "CurrentRouteGoal",
    "DeliveryRequirement", "DeliveryTarget", "GoalOperation", "GoalOutput", "GoalResult",
    "RouteGoal", "RouteModifier", "RouteRole", "StandardCandidateGroup",
    "USER_SUPPLEMENT", "UserGoal", "_INDEPENDENT_WORKER_QUOTES", "_PLAN_ID", "_QUOTED",
    "assemble_goals", "assess_request", "assigned_goals", "bind_dispatch", "catalog_record_identifier",
    "catalog_record_identifies", "clarification_owners", "clause_goals",
    "final_summary_goal", "ground_clauses", "independent_answer_plan",
    "local_answer_component", "local_sources_only", "normalize_clause_number", "operation_prohibition",
    "plan_worker_task", "project_read_ceiling", "project_read_operations", "public_clause_reads", "quoted_catalog_fields",
    "resolve_registered_project_specimens", "samr_detail_heading_fields", "shared_catalog_context", "shared_goal_table",
    "shared_table_requirements", "standard_candidate_group", "standard_catalog_fields", "summary_format_issue", "takeover_reference",
    "user_goals", "worker_scope",
]


def _outcome_routes(routes):
    """Resolve one-based references before discarding non-outcome positions."""
    routes = [RouteGoal.model_validate(route.model_dump()) for route in routes]
    positions = {}
    for index, route in enumerate(routes, 1):
        if route.role == "outcome":
            positions[index] = len(positions) + 1
    if not positions:
        raise ValueError("Requirements and methods need an independent outcome")
    attached = {i: [] for i in positions}
    for route in routes:
        if route.role == "outcome":
            if route.for_goals or route.need is None:
                raise ValueError("An outcome needs its own capability and cannot be attached as a requirement")
            continue
        if not route.for_goals or not set(route.for_goals) <= positions.keys():
            raise ValueError("A requirement or method must refer to its outcome positions")
        if (route.need is not None or route.output or route.operation or route.depends_on or route.context
                or route.required_rows or route.clarification_inputs or route.source_context
                or route.delivery_requirements or route.execution_methods or route.inspection_path
                or route.analysis_from_conversation or route.source_plan_version_id or route.outcome_basis or route.work_order):
            raise ValueError("A requirement or method cannot carry an independent operation or nested assignment")
        for owner in set(route.for_goals):
            attached[owner].append(route)
    result = []
    for index, route in enumerate(routes, 1):
        if index not in positions:
            continue
        if not set(route.depends_on) <= positions.keys():
            raise ValueError("A dependency must refer to an outcome, not a requirement or method")
        requirements = [*route.delivery_requirements, *(DeliveryRequirement(kind=item.role.removesuffix("_requirement"), text=item.task)
                        for item in attached[index] if item.role != "execution_method")]
        methods = [*route.execution_methods, *(item.task for item in attached[index] if item.role == "execution_method")]
        if len({*route.context, *(item.text for item in requirements), *methods}) > 24:
            raise ValueError("Keep each outcome's supporting inputs within 24 spans")
        result.append(route.model_copy(update={"depends_on": [positions[i] for i in route.depends_on],
                                               "delivery_requirements": requirements, "execution_methods": methods}))
    return result


def _validate_context_owners(question, routes, owners):
    """A shared input cannot absorb another worker's task or change a modifier's recipients."""
    separators = " \t\n\r：:；;。"
    inputs = {}
    for index, route in enumerate(routes, 1):
        for text in route.context:
            # A restored goal may repeat its own typed annotation in context.
            if index in owners.get(text, ()) and all(set(routes[i - 1].input_refs) == set(route.input_refs) for i in owners[text]):
                continue
            inputs.setdefault(text.strip(separators), set()).add(index)
            for other in routes:
                if other is not route and (other.task in text or text in other.task and question.count(text) == 1):
                    raise ValueError("Keep each worker's context distinct from other outcome excerpts")
    for fragment, indices in owners.items():
        for text, recipients in inputs.items():
            if len(recipients) == 1 or not (fragment in text or text in fragment):
                continue
            method = any(fragment in r.execution_methods for r in routes)
            source = any(item.kind == "source" and item.text == fragment for r in routes for item in r.delivery_requirements)
            same = fragment.strip(separators) == text
            if method and (not same or recipients != indices) or source and same:
                raise ValueError("Use distinct, nonoverlapping excerpts for inputs and differently scoped modifiers")


def _shared_clause(routes, index, fragment, owners):
    """An embedded annotation must be one complete, visible clause with compatible owners."""
    route = routes[index - 1]
    text = _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(route.task))
    before, found, after = text.partition(fragment)
    boundaries = "，,；;。！？!?\n"
    if (not found or not before or before[-1] not in boundaries or after and after[0] not in boundaries
            or any(c in boundaries for c in fragment)):
        return False
    for i in owners:
        recipient = routes[i - 1]
        if recipient.need != route.need and index not in recipient.depends_on:
            return False
        if any(item.kind == "source" and item.text == fragment for item in recipient.delivery_requirements):
            return False
    return True


def _bind_spans(question, routes, *, require_coverage):
    """Bind quoted spans to the original message. Never infer how many outcomes it contains."""
    used = set()
    owners = {}
    for index, route in enumerate(routes, 1):
        for fragment in [*(r.text for r in route.delivery_requirements), *route.execution_methods]:
            owners.setdefault(fragment, set()).add(index)
    _validate_context_owners(question, routes, owners)
    contexts = {}
    visible = {}
    for index, route in enumerate(routes, 1):
        for fragment, indices in owners.items():
            start = question.find(fragment)
            end = question.find(route.task) + len(route.task)
            if start >= 0 and end - len(route.task) < start < end < start + len(fragment):
                if (indices != {index} or not any(r.kind == "output" and r.text == fragment for r in route.delivery_requirements)
                        or not operation_prohibition(fragment[end - start:])):
                    raise ValueError("Use distinct, nonoverlapping output and task spans")
            if fragment not in route.task:
                continue
            source = any(r.kind == "source" and r.text == fragment for r in route.delivery_requirements)
            same_inputs = all(set(routes[i - 1].input_refs) == set(route.input_refs) for i in indices)
            tail = route.task.removeprefix(fragment)
            inline_source = source and (len(indices) > 1 or tail[:1].isalnum())
            embedded_prefix = route.task.startswith(fragment) and not inline_source
            embedded_shared = (len(indices) > 1 and not source and question.count(fragment) == 1
                               and any(question.find(routes[i - 1].task) > question.find(fragment) for i in indices))
            if (index not in indices or (source and not same_inputs) or embedded_prefix
                    or embedded_shared and not _shared_clause(routes, index, fragment, indices)):
                raise ValueError("Use distinct, nonoverlapping excerpts or bind the modifier to its containing outcome")
        fragments = [*route.context, *(item.text for item in route.delivery_requirements), *route.execution_methods]
        contexts[route.task] = list(dict.fromkeys(fragments))
        for part in (route.task, *fragments):
            if not part.strip() or part not in question:
                field = "context" if part in route.context else "task or requirement"
                raise ValueError(f"Invalid {field} at outcome position {index}. Use distinct excerpts. "
                                 "请逐字摘录连续用户原文，勿填运行状态或推断。没有额外用户条件时省略 context。")
            start = question.index(part)
            covered = set(range(start, start + len(part)))
            if part == route.task and used.intersection(covered):
                raise ValueError("Each outcome requires a distinct anchor. Use distinct, nonoverlapping outcome spans")
            if part == route.task:
                used.update(covered)
            visible[part] = worker_scope(part) if start < len(worker_scope(question)) else ""
    for part in visible:
        start = question.index(part)
        used.update(range(start, start + len(part)))
        if part in owners:
            for occurrence in re.finditer(re.escape(part), question):
                used.update(range(*occurrence.span()))
    for marker in re.finditer(r"(?m)^\s*\d+[.、)](?=\s)", question):
        used.update(range(*marker.span()))
    missing = "".join(c for i, c in enumerate(question) if i not in used)
    if require_coverage and any(c.isalnum() for c in missing):
        prior = [{"task": visible[r.task][:160], "depends_on": r.depends_on} for r in routes]
        raise ValueError(f"A separately requested span is missing. 尚未覆盖：{worker_scope(missing)[:300]}。"
                         "请核对原目标、依赖和 context。" + json.dumps(prior, ensure_ascii=False)[:1200])
    return contexts, visible


def assess_request(question, routes, *, supplements=(), clarification_prompts=(), honor_registered_scope=True, coordination_version=None, require_coverage=True):
    """Bind the lead's semantic decision to the original turn before allowing execution."""
    fresh_route = any(isinstance(route, CurrentRouteGoal) for route in routes)
    if fresh_route and any(r.task == "@current_request" for r in routes):
        route = routes[0]
        if (coordination_version != 1 or len(routes) != 1 or route.need not in {"self_contained", "provided_material"} or route.output != "answer"
                or route.operation not in {"read", "compose", "compute"} or route.context or route.source_context
                or route.work_order or route.depends_on):
            raise ValueError("仅单个本地答复或文件成果可引用整份原请求。分工、依赖或外部取证须逐项目标摘录原文。")
        # Expand before source coverage, count, scope and input checks. Never save the alias.
        routes = [CurrentRouteGoal.model_validate({**route.model_dump(), "task": question})]
    if coordination_version not in {None, 1} or isinstance(coordination_version, bool):
        raise ValueError("Unsupported task coordination version")
    routes = _outcome_routes(routes)
    if coordination_version is None and any(r.need == "provided_material" or r.input_refs or r.delivery_target for r in routes):
        raise ValueError("Input and delivery references require a server-issued task contract")
    if supplements:
        supplied = {USER_SUPPLEMENT.strip() + text for text in supplements}
        if any(r.task in supplied for r in routes) and any(r.depends_on for r in routes):
            raise ValueError("Supplementary inputs cannot declare dependencies")
        routes = [r.model_copy(update={"task": r.task.partition(USER_SUPPLEMENT)[0]}) for r in routes if r.task not in supplied]
    if any(r.need == "unavailable" and not r.reason.strip() for r in routes):
        raise ValueError("An unavailable goal must explain its missing prerequisite")
    dependencies = {i: tuple(dict.fromkeys(route.depends_on)) for i, route in enumerate(routes, 1)}
    resolved = set()
    while len(resolved) < len(dependencies):
        ready = {i for i, upstream in dependencies.items() if i not in resolved and all(j in resolved for j in upstream)}
        if not ready:
            raise ValueError("Goal dependencies must be acyclic and refer to other goals in the request")
        resolved.update(ready)
    source_contexts = {}
    previous_public = []
    for route_index, route in enumerate(routes, 1):
        if route.constraints.project_reads:
            project_read_operations(route.constraints.model_dump())
        excerpt = route.source_context.strip() if route.need == "public_source" else ""
        if excerpt and not any(excerpt in text for text in previous_public):
            raise ValueError("Source context must quote an earlier public goal within its worker-visible scope. "
                             f"Invalid source_context at outcome position {route_index}。"
                             "当前 task 已写明主体时 source_context 必须留空；否则仅逐字摘录前一个公开目标中最短的主体，不能复制整个请求或拼接多个目标。")
        if route.need == "public_source":
            text = worker_scope(route.task)
            previous_public.append(text)
        source_contexts[route.task] = excerpt
    contexts, visible_context = _bind_spans(question, routes, require_coverage=require_coverage)
    goals = tuple(UserGoal(id=f"g{i}", text=r.task, need=r.need, reason=r.reason if r.need == "unavailable" else "",
        clarification_inputs=tuple(dict.fromkeys(r.clarification_inputs)), source_context=source_contexts[r.task],
        output=r.output, operation=r.operation, required_rows=tuple(dict.fromkeys(r.required_rows)),
        context=tuple(contexts[r.task]), depends_on=tuple(f"g{j}" for j in dependencies[i]),
        delivery_requirements=tuple(dict.fromkeys((item.kind, item.text) for item in r.delivery_requirements)),
        execution_methods=tuple(dict.fromkeys(r.execution_methods)), outcome_basis=r.outcome_basis,
        input_refs=tuple(dict.fromkeys(r.input_refs)), work_order=r.work_order if coordination_version == 1 else None,
        delivery_target=r.delivery_target.model_dump(mode="json", exclude_none=True) if r.delivery_target else None,
        worker_context=tuple(dict.fromkeys(visible_context[fragment] for fragment in contexts[r.task] if visible_context[fragment])))
        for i, r in enumerate(routes, 1))
    if any(index > len(supplements) for g in goals for index in g.clarification_inputs):
        raise ValueError("A clarification must refer to an answered field of this request")
    owners = clarification_owners(goals, question, clarification_prompts or [""] * len(supplements))
    if len(goals) > 1 and any(worker_scope(value) and not group for value, group in zip(supplements, owners, strict=True)):
        raise ValueError("Assign each answered clarification to its original goal")
    checked = []
    for g in goals:
        if g.operation == "execute_plan" and g.need not in {"project", "unavailable"}:
            raise ValueError("An executable project plan needs project access")
        answer_only = g.output == "answer" and (coordination_version == 1 or g.need == "self_contained")
        if g.need == "provided_material" and not g.input_refs:
            raise ValueError("Provided-material work must select its actual input_refs")
        if g.delivery_target and g.output != "answer":
            raise ValueError("Generic delivery targets apply to answer; domain artifacts keep their own delivery contract")
        if answer_only and g.operation == "preview":
            g = replace(g, operation="compose")
        if (g.output and g.operation and g.operation not in _OPERATIONS_BY_OUTPUT[g.output]
                and not (answer_only and g.operation in {"compose", "compute"})):
            raise ValueError("The proposed operation is incompatible with the expected output")
        if g.required_rows and g.output not in _DOCUMENT_OUTPUTS:
            raise ValueError("Required rows need a document delivery")
        inputs = [worker_scope(g.text), *g.worker_context,
                  *(worker_scope(value) for value, group in zip(supplements, owners, strict=True) if len(goals) == 1 or g.id in group)]
        for row in g.required_rows:
            pattern = re.escape(row)
            if re.fullmatch(r"[A-Za-z0-9._-]+", row):
                pattern = rf"(?<![A-Za-z0-9._-]){pattern}(?![A-Za-z0-9._-])"
            if row != row.strip() or not any(re.search(pattern, value) for value in inputs):
                raise ValueError("Required rows must quote identifiers supplied for this goal")
        constraints = routes[len(checked)].constraints.model_dump(exclude_defaults=True)
        if any(not field.strip() or not any(field in value for value in inputs) for field in constraints.get("fields_only", ())):
            raise ValueError("Restricted output fields must quote this goal's inputs")
        for key in ("show_project_id", "show_field_names"):
            if (excerpt := constraints.get(key)) and (g.work_order != "final" or not metadata_display_allowed(key, excerpt, inputs)):
                raise ValueError("Quote the final goal's explicit instruction to display project metadata")
        if constraints.get("all_registered") and not _document_delivery(g):
            raise ValueError("Registered specimen binding requires a project document")
        checked.append(replace(g, constraints=constraints, registered_specimen_scope=bool(
            honor_registered_scope and constraints.get("all_registered"))))
    if len(checked) == 1 and checked[0].work_order == "separate":
        raise ValueError("独立执行的岗位应分别列为目标，不能合并为单一目标。")
    final = [g for g in checked if g.work_order == "final"]
    if final and (len(final) != 1 or not final[0].depends_on or
                  {g.id for g in checked} - {key for g in checked for key in g.depends_on} != {final[0].id}):
        raise ValueError("唯一汇总岗位必须通过 depends_on 收齐所有分支。存在另行交付的目标时不要标为 final。")
    return tuple(checked)


def resolve_registered_project_specimens(goals, registered_ids, *, previously_bound=None):
    """Use only the authenticated project's registration to bind an explicit all-items request."""
    rows = tuple(registered_ids or ())
    result = []
    for goal in goals:
        if not goal.registered_specimen_scope or goal.need == "unavailable":
            result.append(goal)
            continue
        if not rows:
            reason = "本项目尚未登记试件编号，请先登记试件或明确本次所需的试件编号。"
        elif previously_bound is not None and set(previously_bound.get(goal.id, ())) != set(rows):
            reason = "项目登记的试件范围已变化，请按当前登记重新发起本次方案或报告任务。"
        elif set(goal.required_rows) - set(rows):
            reason = "请求中的试件编号与本项目登记清单不一致，请确认本次试件范围。"
        else:
            result.append(replace(goal, required_rows=rows, need="project"))
            continue
        result.append(replace(goal, need="unavailable", reason=reason))
    blocked = {goal.id for goal in result if goal.need == "unavailable" and goal.registered_specimen_scope}
    if blocked:
        while newly_blocked := {goal.id for goal in result if goal.id not in blocked and blocked.intersection(goal.depends_on)}:
            blocked.update(newly_blocked)
        result = [replace(goal, need="unavailable", reason="前置交付的试件范围尚未确认，当前目标须等待该范围明确。")
                  if goal.id in blocked and goal.need != "unavailable" else goal for goal in result]
    return tuple(result)


def user_goals(text, *, attach_delivery=True):
    return (UserGoal("g1", text),)


def assigned_goals(goals, assignment, *, web, declared, bound=False):
    """New assignments carry explicit IDs. Recover unambiguous older assignments from their task."""
    candidates = [g for g in goals if bound and declared or g.need == "unclassified" or g.web == web]
    known = {g.id for g in goals}
    if declared and (not isinstance(declared, list) or not all(isinstance(i, str) and i in known for i in declared)):
        return []
    matches = [g.id for g in candidates if (not declared or g.id in declared) and (bound and declared or _has_scope(assignment, g.text))]
    return matches if declared or len(matches) == 1 else []


def clarification_owners(goals, original, prompts):
    """Resolve an issued field against the original order, even if intake reordered the goals."""
    ordered = sorted(goals, key=lambda goal: original.find(goal.text))
    # Legacy clarification prompts index the original list, not the lead's reordered route.
    digits = ("", *"一二三四五六七八九")
    positions = {}
    for position, goal in enumerate(ordered, 1):
        tens, units = divmod(position, 10)
        numeral = (digits[tens] if tens > 1 else "") + ("十" if tens else "") + digits[units]
        positions[f"第{position}项"] = positions[f"第{numeral}项"] = goal.id
    result = []
    for index, prompt in enumerate(prompts, 1):
        owners = set()
        remaining = prompt
        for goal in sorted(ordered, key=lambda g: len(g.text), reverse=True):
            if goal.text in remaining:
                owners.add(goal.id)
                remaining = remaining.replace(goal.text, "\n")
        owners.update(gid for label, gid in positions.items() if label in remaining)
        routed = {g.id for g in goals if index in g.clarification_inputs}
        if owners and routed - owners:
            raise ValueError("The proposed recipient differs from the issued clarification")
        result.append(routed or (owners if len(owners) == 1 else set()))
    return result


def assemble_goals(goals, declaration, bindings, *, web_enabled, web_notice, ground):
    """Render only accepted goal sections; an uncovered sibling cannot remove a completed one."""
    submitted = {}
    for item in declaration.goal_results:
        submitted[item.goal_id] = None if item.goal_id in submitted else item
    rows = []
    for goal in goals:
        items = bindings.get(goal.id, {})
        item = submitted.get(goal.id)
        gap = goal.gap
        if goal.need == "unavailable":
            body, ids, status = gap, [], "gap"
        elif goal.web and not web_enabled:
            body, ids, status = web_notice, [], "gap"
        elif item and item.status == "gap":
            body, ids, status = gap, [], "gap"
        elif item and item.status in {"completed", "partial"} and item.source_call_ids and set(item.source_call_ids) <= items.keys():
            ids = list(dict.fromkeys(item.source_call_ids))
            body, status = item.answer if item.result_ref is not None else item.answer.strip(), item.status
        else:
            ids, body, status = [], gap, "gap"
        if status != "gap":
            try:
                if not body:
                    # A reviewed preview can cite its completed plan node. Grounding must still
                    # recover one unambiguous original from that receipt, never the review note.
                    source = items[ids[0]] if len(ids) == 1 else None
                    if not (goal.output in _DOCUMENT_OUTPUTS and goal.operation == "preview" and status == "completed"
                            and item.review_note.strip() and item.result_ref is None and isinstance(source, dict)
                            and source.get("node_id") and source.get("state") == "completed"):
                        raise ValueError("Empty goal result")
                body = ground(goal, body, ids)
                if not body:
                    raise ValueError("No verified goal result")
            except ValueError:
                # A bad section cannot invalidate independently accepted siblings.
                ids, body, status = [], gap, "gap"
            else:
                if len(goals) == 1 and goal.constraints.get("table") == "only":
                    projected = _sole_answer_table(body, goal.constraints.get("blank_rows"))
                    if projected:
                        body = projected
                    else:
                        status = "partial"
        # Model submission limits do not truncate the verified original recovered by the server.
        rows.append(GoalResult.model_construct(goal_id=goal.id, answer=body, status=status, source_call_ids=ids,
            result_ref=item.result_ref if item and status != "gap" else None,
            review_note=item.review_note if item and status != "gap" else ""))
    return "\n\n".join(dict.fromkeys(row.answer for row in rows)), rows


def shared_private_document(goals):
    return bool(goals) and all(g.need == "project" and g.constraints.get("library") == "private"
                               and g.output == "answer" and g.operation == "read" and not g.depends_on for g in goals)
