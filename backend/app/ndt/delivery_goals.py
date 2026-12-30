"""Bind authored goals to their original spans, dependencies and delivery requirements."""

import re
from dataclasses import replace

from app.ndt.goal_clauses import ClauseGoal, StandardCandidateGroup, clause_goals, ground_clauses, normalize_clause_number, public_clause_reads, standard_candidate_group
from app.ndt.goal_dispatch import _document_delivery, _independent_worker_count, _parallel_stage, bind_dispatch, final_summary_goal, independent_answer_plan, local_answer_component, project_read_ceiling, project_read_operations
from app.ndt.goal_routes import (
    _PLAN_EXECUTION_COMMAND,
    _PLAN_REQUEST_PURPOSE,
    _REQUEST_PURPOSE,
    _align_private_read_context,
    _coordinated_catalog_identifier,
    _counted_outcome_list,
    _explicit_registered_specimen_scope,
    _fold_shared_presentation,
    _fold_supplied_calculation,
    _normalize_purpose,
    _normalize_source_lookup_prefix,
    _outcome_routes,
    _output_constraint_tail,
    _redundant_method_contexts,
    _share_inline_catalog_source,
    _shared_answer_clause,
    _single_execution_plan,
    _trim_shared_assignment_context,
    explicit_official_catalog_lookup,
    shared_private_document,
)
from app.ndt.goal_scope import (
    _BOUNDARY,
    _CONVERSATION_REPLY,
    _DELIVERY_MODIFIER,
    _DOCUMENT_OUTPUTS,
    _ENUMERATION,
    _INDEPENDENT_WORKER_QUOTES,
    _INDEPENDENT_WORKERS,
    _LIST_ITEM,
    _NEXT_REQUEST,
    _OPERATIONS_BY_OUTPUT,
    _PLAN_ID,
    _POINT_LIST_INTRO,
    _QUALIFIER,
    _QUOTED,
    _SOURCE_REFERENCE,
    _WAIT_CLAUSE,
    SUPPLIED,
    USER_SUPPLEMENT,
    CatalogField,
    CatalogFieldRequest,
    GoalOperation,
    GoalOutput,
    RouteRole,
    _has_scope,
    _lead_only_boundary,
    _ordinal_number,
    _outer_list_items,
    _referenced_goal_count,
    catalog_record_identifier,
    catalog_record_identifies,
    declared_goal_count,
    formal_draft_request,
    leading_greeting,
    local_sources_only,
    lookup_miss_only,
    operation_prohibition,
    plan_worker_task,
    quoted_catalog_fields,
    samr_detail_heading_fields,
    shared_catalog_context,
    standard_catalog_fields,
    takeover_reference,
    worker_scope,
)
from app.ndt.goal_tables import _sole_answer_table, _table_only_instruction, shared_goal_table, shared_table_requirements, summary_format_issue
from app.ndt.goal_types import CurrentRoute, CurrentRouteGoal, DeliveryRequirement, DeliveryTarget, GoalResult, RouteGoal, RouteModifier, UserGoal

__all__ = [
    "CatalogField", "CatalogFieldRequest", "ClauseGoal", "CurrentRoute", "CurrentRouteGoal",
    "DeliveryRequirement", "DeliveryTarget", "GoalOperation", "GoalOutput", "GoalResult",
    "RouteGoal", "RouteModifier", "RouteRole", "SUPPLIED", "StandardCandidateGroup",
    "USER_SUPPLEMENT", "UserGoal", "_INDEPENDENT_WORKER_QUOTES", "_PLAN_ID", "_QUOTED",
    "assemble_goals", "assess_request", "assigned_goals", "bind_dispatch", "catalog_record_identifier",
    "catalog_record_identifies", "clarification_owners", "clause_goals", "declared_goal_count", "explicit_official_catalog_lookup",
    "final_summary_goal", "formal_draft_request", "ground_clauses", "independent_answer_plan", "leading_greeting",
    "local_answer_component", "local_sources_only", "lookup_miss_only", "normalize_clause_number", "operation_prohibition",
    "plan_worker_task", "project_read_ceiling", "project_read_operations", "public_clause_reads", "quoted_catalog_fields",
    "resolve_registered_project_specimens", "samr_detail_heading_fields", "shared_catalog_context", "shared_goal_table", "shared_private_document",
    "shared_table_requirements", "standard_candidate_group", "standard_catalog_fields", "summary_format_issue", "takeover_reference",
    "user_goals", "worker_scope",
]




def _canonical_span(text):
    return re.sub(r"[\s，。；、！？,:;!?：]+", "", text).casefold()


def assess_request(question, routes, *, supplements=(), clarification_prompts=(), honor_registered_scope=True, coordination_version=None):
    """Bind the lead's semantic decision to the original turn before allowing execution."""
    # Saved RouteGoal contracts keep their issued IDs. Only a fresh classification
    # may be corrected against newly recognized explicit referential counts.
    fresh_route = any(isinstance(route, CurrentRouteGoal) for route in routes)
    if fresh_route and coordination_version == 1 and len(routes) == 1 and routes[0].task == "@current_request":
        route = routes[0]
        if (route.need not in {"self_contained", "provided_material"} or route.output != "answer"
                or route.operation not in {"read", "compose", "compute"} or route.context or route.source_context
                or route.work_order or route.depends_on or _PLAN_EXECUTION_COMMAND.search(question)):
            raise ValueError("仅单个本地答复或文件成果可引用整份原请求。分工、依赖或外部取证须逐项目标摘录原文。")
        # Expand before source coverage, count, scope and input checks. Never save the alias.
        routes = [CurrentRouteGoal.model_validate({**route.model_dump(), "task": question})]
    greeting = leading_greeting(question)
    request_text = question.removeprefix(greeting) if fresh_route else question
    referenced_count = _referenced_goal_count(request_text) if fresh_route else 0
    if fresh_route and not declared_goal_count(request_text, explicit_only=True):
        routes = _fold_shared_presentation(routes, request_text)
    routes = _outcome_routes(routes, request_text if coordination_version == 1 else "")
    if coordination_version not in {None, 1} or isinstance(coordination_version, bool):
        raise ValueError("Unsupported task coordination version")
    if coordination_version is None and any(r.need == "provided_material" or r.input_refs or r.delivery_target for r in routes):
        raise ValueError("Input and delivery references require a server-issued task contract")
    authored = question.removeprefix(greeting)
    explicit_plan = bool(_PLAN_EXECUTION_COMMAND.search(authored))
    if fresh_route and not explicit_plan and coordination_version is None:
        routes = _fold_supplied_calculation(authored, routes)
    purpose = _REQUEST_PURPOSE.match(authored) or (_PLAN_REQUEST_PURPOSE.match(authored) if explicit_plan else None)
    source_prefixes = set()
    if purpose:
        if fresh_route:
            routes = _normalize_purpose(authored, routes, purpose)
        routes, source_prefixes = _normalize_source_lookup_prefix(authored[purpose.end():], routes)
    if referenced_count and len(routes) != referenced_count:
        raise ValueError(f"The user's coordinated fact request declares {referenced_count} outcomes; "
                         "keep each independently answerable fact as an outcome and attach shared requirements to all its outcomes")
    original = _canonical_span(question)
    if supplements:
        # Clarification adds input to an existing goal. Only user-authored spans of
        # the original request can identify a new delivery in this turn.
        supplied = [_canonical_span(USER_SUPPLEMENT + text) for text in supplements]
        scoped = []
        for route in routes:
            anchor = _canonical_span(route.task)
            if anchor not in original and any(anchor in item for item in supplied):
                if any(r.depends_on for r in routes):
                    raise ValueError("A dependency must refer to a goal of the original request")
                continue
            task = route.task if anchor in original else route.task.partition(USER_SUPPLEMENT.strip())[0].strip()
            scoped.append(route.model_copy(update={"task": task}) if task != route.task else route)
        routes = scoped
    tasks = [_canonical_span(r.task) for r in routes]
    if not tasks or len(tasks) != len(set(tasks)) or any(not task or task not in original for task in tasks):
        rejected = [index for index, task in enumerate(tasks, 1)
                    if not task or task not in original or tasks.count(task) > 1]
        raise ValueError("Each goal must have a distinct anchor in the user's request. "
                         f"Invalid task at outcome positions {rejected}。task 须逐字摘录一段连续原文，不改写、拼接或重复目标；"
                         "仅 public_source 的前文主体指代使用 source_context，已提供材料通过 input_refs 绑定。")
    declared = declared_goal_count(request_text)
    if declared and (outer := _outer_list_items(request_text)) and len(outer) == declared:
        if not declared_goal_count(request_text, explicit_only=True):
            # An unnumbered declaration can list typed requirements as well as
            # results. Discount only items entirely covered by owned modifiers;
            # ordinary result items keep the original anti-merge check.
            modifiers = sorted({_canonical_span(text) for route in routes
                                for text in [*(r.text for r in route.delivery_requirements), *route.execution_methods]}, key=len, reverse=True)
            outcomes = []
            for item in outer:
                remaining_item = _canonical_span(item)
                for modifier in modifiers:
                    remaining_item = remaining_item.replace(modifier, "", 1)
                if remaining_item:
                    outcomes.append(item)
            outer, declared = outcomes, len(outcomes)
        if len(routes) != len(outer) or any(sum(task in _canonical_span(item) or _canonical_span(item) in task for task in tasks) != 1
                                             for item in outer):
            raise ValueError("A separately requested outcome is missing or its supporting materials were split")
    if len(routes) < declared:
        raise ValueError("A separately requested outcome is missing from the routing decision")
    intro, items = _counted_outcome_list(question)
    if intro:
        matches = [tuple(route.task for route in routes if (position := question.find(route.task, start, end)) >= 0
                         and _canonical_span(question[max(position, content):position + len(route.task)])) for start, content, end in items]
        if any(len(match) != 1 for match in matches) or {task for match in matches for task in match} != set(r.task for r in routes):
            if fresh_route:
                raise ValueError("Each explicitly numbered outcome needs its own task excerpt")
            intro = None
    routes, inline_sources = _share_inline_catalog_source(question, routes, fresh=fresh_route)
    routes, private_annotations = _align_private_read_context(question, routes)
    if fresh_route and coordination_version == 1:
        routes = _trim_shared_assignment_context(question, routes)
    contexts, contexts_to_cover = _verify_coverage(
        question, routes, fresh_route, coordination_version, greeting, intro, purpose, inline_sources, private_annotations, source_prefixes)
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
    positions = sorted(question.index(route.task) for route in routes)
    visible_context = {}
    for fragment in contexts_to_cover:
        start = question.index(fragment)
        previous = max((position for position in positions if position < start), default=0)
        visible_context[fragment] = "" if _lead_only_boundary(question[previous:start]) else worker_scope(fragment)
    previous_public = []
    previous_route, previous_source = None, ""
    for route_index, route in sorted(enumerate(routes, 1), key=lambda item: question.index(item[1].task)):
        # This optional public-source annotation never grants input access or
        # covers request text. Keep non-public scopes solely in their bound inputs.
        excerpt = route.source_context.strip() if route.need == "public_source" else ""
        if excerpt and not any(excerpt in text for text in previous_public):
            raise ValueError("Source context must quote an earlier public goal within its worker-visible scope. "
                             f"Invalid source_context at outcome position {route_index}。"
                             "当前 task 已写明主体时 source_context 必须留空；否则仅逐字摘录前一个公开目标中最短的主体，不能复制整个请求或拼接多个目标。")
        if route.need == "public_source":
            text = worker_scope(route.task)
            if fresh_route and not excerpt and previous_route is not None and previous_route.need == "public_source":
                excerpt = _coordinated_catalog_identifier(question, previous_route.task, route.task, previous_source)
            if not excerpt and (ref := _SOURCE_REFERENCE.search(text)):
                noun = (ref[1] or ref[2]).casefold()
                matching = [text for text in previous_public if noun in text.casefold()]
                if len(matching) == 1:
                    excerpt = matching[0]
                elif previous_public:
                    raise ValueError("Resolve the referenced source with an exact source_context or group its dependent fields")
            previous_public.append(text)
            previous_source = excerpt or text
        previous_route = route
        source_contexts[route.task] = excerpt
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
    if fresh_route and explicit_plan and len(goals) > 1 and not (declared or supplements):
        goals = _single_execution_plan(goals, authored)
    owners = clarification_owners(goals, question, clarification_prompts or [""] * len(supplements))
    if len(goals) > 1 and any(worker_scope(value) and not group for value, group in zip(supplements, owners, strict=True)):
        raise ValueError("Assign each answered clarification to its original goal")
    checked = []
    for g in goals:
        if explicit_plan and (len(goals) == 1 or _PLAN_EXECUTION_COMMAND.search(g.text)) and g.need != "unavailable":
            g = replace(g, need="project", output="answer", operation="execute_plan")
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
        if honor_registered_scope and _document_delivery(g) and _explicit_registered_specimen_scope(inputs):
            g = replace(g, registered_specimen_scope=True)
        checked.append(g)
    if fresh_route and coordination_version == 1 and not explicit_plan:
        count = _independent_worker_count(checked)
        if count >= 2 and (not _parallel_stage(checked, count) or any(
                (wait := _WAIT_CLAUSE.match(text)) and len(goal.depends_on) < _ordinal_number(wait[1])
                for goal in checked for text in (goal.text, *goal.worker_context))):
            raise ValueError(f"用户要求 {count} 路独立执行。并行岗位各填一个 work_order=separate 的 outcome 和各自的 input_refs，"
                             "如有共同前置岗位则各路都依赖它。另设汇总目标，用 depends_on 引用全部所需上游。")
        if count >= 2 and len(checked) == count + 1 and not any(g.work_order for g in checked):
            # Restore omitted roles only for an explicit joint reply over all parallel contributors.
            for join in checked:
                if set(join.depends_on) != {g.id for g in checked if g is not join}:
                    continue
                text = _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(join.text))
                if re.search(r"(?:最后|最终|统一)(?:由)?(?:负责人|主管|主笔|组长)", text) and _CONVERSATION_REPLY.search(text):
                    labelled = [replace(g, work_order="final" if g is join else "separate") for g in checked]
                    if final_summary_goal(labelled):
                        checked = labelled
                break
        final = [g for g in checked if g.work_order == "final"]
        if final and (len(final) != 1 or not final[0].depends_on or
                      {g.id for g in checked} - {key for g in checked for key in g.depends_on} != {final[0].id}):
            raise ValueError("唯一汇总岗位必须通过 depends_on 收齐所有分支。存在另行交付的目标时不要标为 final。")
        if final and count >= 2 and len(final[0].depends_on) == count:
            # The requested parallel stage is unambiguous only for peer inputs of the final worker.
            peers = [g for g in checked if g.id in final[0].depends_on]
            if _parallel_stage(peers, count):
                checked = [replace(g, work_order="separate") if g.id in final[0].depends_on else g for g in checked]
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
    """Segment requests without a goal contract, with an option to replay old IDs."""
    declared = declared_goal_count(text)
    if declared and (outer := _outer_list_items(text)):
        return tuple(UserGoal(f"g{i}", part) for i, part in enumerate(outer, 1))
    masked = _QUOTED.sub(lambda m: "字" * len(m[0]), text)
    spans = sorted({(m.start(), m.end()) for pattern in (_BOUNDARY, _LIST_ITEM) for m in pattern.finditer(masked)})
    parts, start, previous_start = [], 0, 0
    for end, following in [*spans, (len(text), len(text))]:
        if end < start:
            continue
        piece = text[start:end].strip(" ，,。；;")
        if parts and piece.removeprefix("请").startswith(_QUALIFIER):
            parts[-1] += "；" + piece
        elif parts and attach_delivery and not declared and _DELIVERY_MODIFIER.fullmatch(piece.strip()):
            parts[-1] = text[previous_start:end].strip()
        elif piece:
            parts.append(piece)
            previous_start = start
        start = following
    if len(parts) < 2:
        return (UserGoal("g1", text),)
    intro, separator, first = parts[0].partition("。")
    if separator and first and _ENUMERATION.fullmatch(intro):
        parts[0] = first
    return tuple(UserGoal(f"g{i}", part) for i, part in enumerate(parts, 1))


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
    result = []
    for index, prompt in enumerate(prompts, 1):
        owners = set()
        remaining = prompt
        for goal in sorted(ordered, key=lambda g: len(g.text), reverse=True):
            if goal.text in remaining:
                owners.add(goal.id)
                remaining = remaining.replace(goal.text, "\n")
        if not owners:
            # Older questions may name a list position instead of quoting the goal.
            for label in re.findall(r"第\s*([\d零一二两三四五六七八九十]+)\s*(?:项|个(?:目标|问题|任务))", prompt):
                position = _ordinal_number(label)
                if 1 <= position <= len(ordered):
                    owners.add(ordered[position - 1].id)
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
                    raise ValueError("Empty goal result")
                body = ground(goal, body, ids)
            except ValueError:
                # A bad section cannot invalidate independently accepted siblings.
                ids, body, status = [], gap, "gap"
            else:
                if len(goals) == 1 and (table := _table_only_instruction(goal)) is not None:
                    projected = _sole_answer_table(body, table["blank_rows"])
                    if projected:
                        body = projected
                    else:
                        status = "partial"
        # Model submission limits do not truncate the verified original recovered by the server.
        rows.append(GoalResult.model_construct(goal_id=goal.id, answer=body, status=status, source_call_ids=ids,
            result_ref=item.result_ref if item and status != "gap" else None,
            review_note=item.review_note if item and status != "gap" else ""))
    return "\n\n".join(dict.fromkeys(row.answer for row in rows)), rows




def _verify_coverage(question, routes, fresh_route, coordination_version, greeting, intro, purpose, inline_sources,
                     private_annotations, source_prefixes):
    # Cover the original text, including its constraints. A set of individually
    # valid excerpts is insufficient when one of the requested outcomes is missing.
    # Formatting and grammatical list separators carry no work of their own.
    remaining = question
    contexts = {route.task: list(dict.fromkeys([*route.context, *(r.text for r in route.delivery_requirements), *route.execution_methods]))
                for route in routes}
    contexts_to_cover = {fragment for fragments in contexts.values() for fragment in fragments}
    # Keep typed source and output requirements distinct. Normalizing an
    # introductory purpose can leave a redundant annotation within its owner.
    outcome_excerpts = {route.task for route in routes}
    # An explicitly owned output suffix can also constrain sibling answers.
    # Count its original span once while retaining every declared owner.
    redundant_outputs = {item.text for route in routes if route.output == "answer"
                         for item in route.delivery_requirements if item.kind == "output"
                         and route.task.rstrip("。！？.!?").endswith(item.text.rstrip("。！？.!?"))}
    embedded_citations = {item.text for route in routes for item in route.delivery_requirements if item.kind == "citation"
                          and (intro and route.task.endswith(item.text)
                               or route.task.rstrip("。！？.!?").endswith(item.text.rstrip("。！？.!?"))
                               and sum(item.text in owned for owned in contexts.values()) == 1)}
    contained_annotations = {fragment for route in routes for fragment in contexts[route.task]
                             if fragment not in outcome_excerpts and fragment in route.task
                              and (fragment in redundant_outputs or fragment in embedded_citations
                                   or fragment in source_prefixes or fragment in inline_sources
                                  or purpose and sum(fragment in owned for owned in contexts.values()) == 1)}
    contained_annotations.update(private_annotations - outcome_excerpts)
    if coordination_version == 1:
        # Ownership is independent of coverage. A worker can annotate part of
        # its own task, or refine a shared condition for the same set of owners.
        owners_by_span = {span: {task for task, items in contexts.items() if span in items}
                          for span in contexts_to_cover}
        for span, owners in owners_by_span.items():
            if span in outcome_excerpts or span not in question:
                continue
            if len(owners) == 1 and span in worker_scope(next(iter(owners))):
                contained_annotations.add(span)
            elif fresh_route and len(owners) > 1 and _shared_answer_clause(question, span, [r for r in routes if r.task in owners], routes):
                contained_annotations.add(span)
            elif any(span in longer and longer != span and owners == peers and longer in question
                     and _canonical_span(longer) != _canonical_span(span)
                     and re.search(r"(?:^|[，。；、！？,:;!?：\n])\s*" + re.escape(span), longer)
                     and span in _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(longer))
                     for longer, peers in owners_by_span.items()):
                contained_annotations.add(span)
        # Typed source annotations can be shared within one public lookup or
        # between fields bound to the same attachments. Never infer a new owner.
        for route in routes:
            if route.need == "public_source":
                kinds = {"source"}
            elif route.need == "provided_material" and route.input_refs:
                kinds = {"source", "citation"}
            else:
                continue
            typed = {item.text for item in route.delivery_requirements
                     if item.kind in kinds and item.text in worker_scope(route.task)}
            for fragment in typed - outcome_excerpts:
                owners = [peer for peer in routes if fragment in contexts[peer.task]]
                if all(peer.need == route.need and set(peer.input_refs) == set(route.input_refs)
                       and any(item.text == fragment and item.kind in kinds
                               for item in peer.delivery_requirements) for peer in owners):
                    contained_annotations.add(fragment)
    if any(not _canonical_span(fragment) for fragment in contexts_to_cover):
        raise ValueError("Context must quote a distinct source span of the original request")
    coverage_contexts = list(contexts_to_cover - _redundant_method_contexts(question, routes))
    if fresh_route and coordination_version == 1:
        by_task = {r.task: r for r in routes}
        for index, span in enumerate(coverage_contexts):
            owners = owners_by_span[span]
            if len(owners) == 1 and (tail := _output_constraint_tail(question, by_task[next(iter(owners))], span)):
                coverage_contexts[index] = tail
    for fragment in sorted([*outcome_excerpts, *coverage_contexts], key=len, reverse=True):
        start = remaining.find(fragment)
        while start >= 0 and not question.startswith(fragment, start):
            start = remaining.find(fragment, start + 1)
        if start < 0:
            if fragment in contained_annotations:
                continue
            raise ValueError("Goal and context excerpts must be distinct, nonoverlapping spans of the original request. "
                             f"请核对重复或非原文片段 {fragment[:120]!r}，为每个岗位保留不同的 task，共同条件只摘一次。")
        remaining = remaining[:start] + "\n" * len(fragment) + remaining[start + len(fragment):]
    if intro:
        # The numbered header has no work of its own once every list item is bound.
        remaining = remaining[:intro.start()] + "\n" * len(intro[0]) + remaining[intro.end():]
    remaining = remaining.removeprefix(greeting)
    request_body = question.removeprefix(greeting)
    if ((intro := _POINT_LIST_INTRO.match(request_body)) and _LIST_ITEM.match(request_body, intro.end())
            and remaining.startswith(intro[0])):
        # Numbered points can mix outcomes, conditions and methods. The markers
        # and the list introduction still leave every substantive span to cover.
        remaining = remaining[intro.end():]
    remaining = _LIST_ITEM.sub("", remaining)
    missing = []
    for fragment in re.split(r"[\n，。；、！？,:;!?：]+", remaining):
        fragment = fragment.strip()
        if (fresh_route and coordination_version == 1 and (wait := _WAIT_CLAUSE.fullmatch(fragment))
                and _ordinal_number(wait[1]) >= 2 and question.count(fragment) == 1):
            # Retain an omitted wait only when its immediately following outcome
            # already declares that many distinct upstream inputs.
            following = question.partition(fragment)[2].lstrip(" \t\r\n，,；;：:")
            owners = [r for r in routes if following.startswith(r.task)
                      and len(set(r.depends_on)) == _ordinal_number(wait[1])]
            if len(owners) == 1 and fragment in worker_scope(question):
                contexts[owners[0].task].append(fragment)
                contexts_to_cover.add(fragment)
                continue
        if (fresh_route and coordination_version == 1 and _INDEPENDENT_WORKERS.fullmatch(fragment)
                and fragment in worker_scope(question) and sum(not r.depends_on for r in routes) >= 2):
            # A standalone dispatch directive belongs to the initial assignments.
            # Never discard missing data, instructions or output conditions.
            for route in routes:
                if not route.depends_on:
                    contexts[route.task].append(fragment)
            contexts_to_cover.add(fragment)
            continue
        if fragment and not (_ENUMERATION.fullmatch(fragment) or re.fullmatch(_NEXT_REQUEST, fragment)
                             or re.fullmatch(r"并且?|和|与|及|同时|以及|and(?: also| then)?|also|as well as", fragment, re.I)):
            missing.append(fragment[:160])
            if len(missing) == 4:
                break
    if missing:
        raise ValueError("A separately requested outcome or constraint is missing from the routing decision. "
                         "尚未覆盖的用户原文片段：" + "、".join(map(repr, missing)))
    return contexts, contexts_to_cover
