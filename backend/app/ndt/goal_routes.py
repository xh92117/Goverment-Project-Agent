"""Validate excerpt ownership, shared requirements and references in a submitted route."""

import re
from dataclasses import replace

from app.ndt.goal_scope import (
    _ACCESS_LIMIT,
    _AGGREGATE_ONLY,
    _ANSWER_CITATION,
    _COORDINATED_CATALOG_FIELD,
    _DELIVERY_MODIFIER,
    _EXAMPLE_OR_CONDITION,
    _INDEPENDENT_WORKER_QUOTES,
    _INDEPENDENT_WORKERS,
    _LIST_ITEM,
    _NEGATED_SCOPE,
    _QUOTED,
    _REGISTERED_SCOPE,
    _SCOPE_EXCEPTION,
    _SCOPE_PREFIX,
    _SCOPE_SUFFIX,
    _STANDARD,
    _lead_only_boundary,
    _ordinal_number,
    declared_goal_count,
    leading_greeting,
    local_sources_only,
    operation_prohibition,
    standard_catalog_fields,
    worker_scope,
)
from app.ndt.goal_tables import _COMMON_TABLE, _TABLE_CLAUSE, _TABLE_ROW_CITATION
from app.ndt.goal_types import CurrentRouteGoal, DeliveryRequirement, RouteGoal, RouteModifier


def _access_limit(route, question):
    """Only a complete, declarative access condition can modify another request."""
    if (route.need not in {"self_contained", "project"} or (route.output, route.operation) != ("answer", "read")
            or route.input_refs or route.work_order or route.delivery_target):
        return False
    clause = route.task.strip().rstrip("。；;")
    return bool(_ACCESS_LIMIT.fullmatch(clause) and
                any(part.strip() == clause for part in re.split(r"[。；;\n]", question)))


_REQUEST_PURPOSE = re.compile(r"^\s*(为(?:了|便于|方便)[^，,。！？；;\n]{2,140})[，,]\s*(?=请\S)")
_PLAN_EXECUTION_COMMAND = re.compile(
    r"(?:^|[，,。；;\n])\s*(?:请(?:你)?\s*)?(?:在(?:本|当前)(?:项目|工程)(?:中|内)?\s*)?"
    r"(?:使用|用|调用|通过)\s*(?:现有(?:的)?\s*)?`?ndt_action`?\s+`?operation\s*=\s*plan`?"
    r"(?:\s*在(?:本|当前)(?:项目|工程)(?:中|内)?)?\s*(?:运行|执行|启动)[^。；;\n！？!?]{1,60}(?:计划|任务图)",
    re.I,
)
_PLAN_REQUEST_PURPOSE = re.compile(
    r"^\s*((?:为(?:了|便于|方便)?|(?:本轮|此次|这次)(?:只是|仅是|仅用于))[^，,。！？；;\n]{2,140})[，,。]\s*")
_PLAN_ADDITIONAL_REQUEST = re.compile(
    r"(?:^|[。！？!?，,；;\n])\s*(?:另请|此外(?:还)?请|另外(?:还)?请|另有一项|and separately\b)", re.I)


def _single_execution_plan(goals, authored):
    """Keep one explicit plan and the classified steps of its DAG in one user goal."""
    roots = [goal for goal in goals if _PLAN_EXECUTION_COMMAND.search(goal.text)]
    if len(roots) != 1 or _PLAN_ADDITIONAL_REQUEST.search(authored) or len(authored) > 12000:
        return goals
    root, = roots
    if root.depends_on or any(goal.need == "unavailable" for goal in goals):
        return goals
    resolved = {root.id}
    while ready := {goal.id for goal in goals if goal.id not in resolved and goal.operation == "execute_plan"
                    and goal.depends_on and set(goal.depends_on) <= resolved}:
        resolved.update(ready)
    if len(resolved) != len(goals):
        return goals
    return (replace(root, id="g1", text=authored, need="project", output="answer", operation="execute_plan",
                    context=(), worker_context=(), delivery_requirements=(), execution_methods=()),)


_COUNTED_OUTCOME_INTRO = re.compile(
    r"(?:^|(?<=[，,。；;\n]))\s*(?:请你|请)?\s*(?:分别|逐项)\s*(?:核实|核对|查证|查明|验证|确认|回答)"
    r"\s*(?:以下|下列|下面)?\s*(?P<count>[两一二三四五六七八九十\d]+)\s*项(?:事实|问题|结果)?\s*[：:]\s*")
_SOURCE_LOOKUP_INTRO = re.compile(
    r"(?P<source>(?:请你|请)?\s*(?P<bare>(?:只|仅)?\s*(?:使用|用|通过|从|在|依据|根据)"
    r"[^，,。！？；;：:\n]{1,100}?))(?P<verb>核实|核对|查证|查明|验证|确认)")
_OFFICIAL_DETAIL_SOURCE = re.compile(r"(?:官方(?:标准)?|官网)\s*的?\s*详情页")
_PRIVATE_KNOWLEDGE_SCOPE = (
    r"(?:只|仅)\s*(?:查(?:阅)?|检索|查找|读取|访问|从|用|使用)\s*"
    r"(?:(?:我(?:自己|本人)?|本人|本账号|当前账号)的)?\s*(?:私人|个人|私有)(?:知识库|文档库)"
)
_PRIVATE_NAMED_SOURCE = re.compile(
    rf"(?P<scope>{_PRIVATE_KNOWLEDGE_SCOPE})\s*[，,]\s*(?:请)?\s*(?:打开|查阅|读取|访问|查找)"
    r"\s*(?:《[^》\n]+》|“[^”\n]+”|「[^」\n]+」)\s*[。.!！]?"
)
_COORDINATED_DOCUMENT_FIELD = re.compile(
    r"\s*[,，]?\s*(?:以及|并报告|和|与|及|、)\s*(?:其|该(?:文档|资料)的)?\s*"
    r"(?:首|起始|开头|末|最后|尾|结尾|第[一二三四五六七八九十\d]+)(?:段|句|行|节|页|章)[^。！？\n]+[。！？]?"
)
_VERIFICATION_PURPOSE_TAIL = re.compile(
    r"(?:^|(?<=[。.!?！？；;\n]))\s*(?P<frame>(?:这是|此为|本次为|本轮为)\s*(?:一次|一项)?\s*"
    r"(?:(?:软件|系统|应用|功能|工具|接口|流程|端到端|集成|回归|联调)\s*)+(?:测试|验证|演练|验收)\s*[。！？!?]?)\s*$"
)


def explicit_official_catalog_lookup(text):
    opening = re.split(r"[。！？；;\n]", worker_scope(text.removeprefix(leading_greeting(text))), maxsplit=1)[0]
    source = _SOURCE_LOOKUP_INTRO.match(opening)
    return bool(source and _OFFICIAL_DETAIL_SOURCE.search(source["source"]) and standard_catalog_fields(opening))


def _counted_outcome_list(question):
    visible = re.sub(r"```[\s\S]*?```|`[^`]*`|‘[^’]*’|'[^'\n]*'", lambda m: "字" * len(m[0]), question)
    visible = _QUOTED.sub(lambda m: "字" * len(m[0]), visible)
    chars, depth = list(visible), 0
    for index, char in enumerate(visible):
        if char in "（(" and (depth or not _LIST_ITEM.match(visible, index)):
            depth += 1
        if depth:
            chars[index] = "字"
            if char in "）)":
                depth -= 1
    visible = "".join(chars)
    intro = _COUNTED_OUTCOME_INTRO.search(visible)
    if not intro or not _LIST_ITEM.match(visible, intro.end()):
        return None, ()
    count = _ordinal_number(intro["count"])
    markers = list(_LIST_ITEM.finditer(visible, intro.end()))
    ordinals = [re.search(r"[两一二三四五六七八九十\d]+", marker[0]) for marker in markers]
    if len(markers) != count or not all(number and _ordinal_number(number[0]) == index
                                        for index, number in enumerate(ordinals, 1)):
        return None, ()
    return intro, tuple(zip([intro.start(), *(marker.start() for marker in markers[1:])],
                            [marker.end() for marker in markers],
                            [*(marker.start() for marker in markers[1:]), len(question)], strict=True))


def _normalize_purpose(request_text, routes, purpose):
    """Split a verified introductory purpose from excerpts that cross its comma."""
    frame = purpose[1]

    def after_frame(excerpt):
        if excerpt in request_text[purpose.end():]:
            return excerpt
        start = request_text.find(excerpt)
        if 0 <= start < purpose.end():
            return excerpt[purpose.end() - start:].lstrip()
        return excerpt

    owners = {index for index, route in enumerate(routes) if any(after_frame(text) != text for text in (route.task, *route.context))}
    if not owners:
        positions = [request_text.find(route.task) for route in routes]
        owners.add(min(range(len(routes)), key=lambda index: positions[index] if positions[index] >= 0 else len(request_text)))
    result = []
    for index, route in enumerate(routes):
        task = after_frame(route.task)
        if not task:
            raise ValueError("The introductory purpose supports an outcome and cannot be a separate one")
        context = [frame] if index in owners else []
        context.extend(fragment for text in route.context if (fragment := after_frame(text)))
        requirements = [item.model_copy(update={"text": fragment}) for item in route.delivery_requirements
                        if (fragment := after_frame(item.text))]
        methods = [fragment for text in route.execution_methods if (fragment := after_frame(text))]
        result.append(route.model_copy(update={"task": task, "context": list(dict.fromkeys(context)),
                                               "delivery_requirements": requirements, "execution_methods": methods}))
    return result


def _normalize_source_lookup_prefix(body, routes):
    """Recover a typed source prefix shared with an outcome's initial read verb."""
    source = _SOURCE_LOOKUP_INTRO.match(body)
    if not source:
        return routes, set()
    anchored = [route for route in routes if any(body.startswith(route.task, start)
                for start in (0, source.start("bare"), source.start("verb"))) and route.need == "public_source"]
    forms = {body[start:end].rstrip(): body[start:source.start("verb")].rstrip()
             for start in (0, source.start("bare")) for end in (source.start("verb"), source.end())}
    aliases = {item.text: forms[item.text] for route in anchored for item in route.delivery_requirements
               if item.kind == "source" and item.text in forms}
    routes = [route.model_copy(update={"context": [aliases.get(text, text) for text in route.context],
        "delivery_requirements": [item.model_copy(update={"text": aliases[item.text]})
            if item.kind == "source" and item.text in aliases else item for item in route.delivery_requirements]})
        for route in routes]
    return routes, set(aliases.values())


def _coordinated_catalog_identifier(question, preceding, field, preceding_source):
    start = question.find(preceding)
    end = question.find(field)
    if (start < 0 or end < start + len(preceding)
            or not _COORDINATED_CATALOG_FIELD.fullmatch(question[start + len(preceding):end] + worker_scope(field))):
        return ""
    identifiers = {match[0] for match in _STANDARD.finditer(preceding_source) if any(char.isdigit() for char in match[0])}
    return next(iter(identifiers)) if len(identifiers) == 1 else ""


def _share_inline_catalog_source(question, routes, *, fresh):
    ordered = sorted(routes, key=lambda route: question.find(route.task))
    requirements, coordinated = {}, {}
    for preceding, field in zip(ordered, ordered[1:]):
        if preceding.need != "public_source" or field.need != "public_source":
            continue
        preceding_source = preceding.source_context or coordinated.get(preceding.task) or worker_scope(preceding.task)
        record = _coordinated_catalog_identifier(question, preceding.task, field.task, preceding_source)
        requested = field.source_context.strip()
        if not record or requested and requested != record or not (fresh or requested):
            continue
        coordinated[field.task] = record
        lookup = _SOURCE_LOOKUP_INTRO.match(worker_scope(preceding.task))
        source = requirements.get(preceding.task) or (lookup["source"].rstrip() if lookup else "")
        if _OFFICIAL_DETAIL_SOURCE.search(source):
            requirements[preceding.task] = requirements[field.task] = source
    scoped = [route.model_copy(update={"delivery_requirements": [*route.delivery_requirements,
                  DeliveryRequirement(kind="source", text=source)]})
              if (source := requirements.get(route.task)) and not any(
                  item.kind == "source" and _OFFICIAL_DETAIL_SOURCE.search(item.text) for item in route.delivery_requirements)
              else route for route in routes]
    return scoped, set(requirements.values())


def _align_private_read_context(question, routes):
    """Bind shared private document constraints and credit overlapping typed annotations once."""
    private_scope = re.compile(_PRIVATE_KNOWLEDGE_SCOPE)
    excerpts = {route.task: (route.task, *route.context, *(item.text for item in route.delivery_requirements), *route.execution_methods)
                for route in routes}
    private_reads = {route.task for route in routes if route.need == "project" and route.operation in {None, "read"}
                     and any(private_scope.search(worker_scope(text)) for text in excerpts[route.task])}
    if not private_reads:
        return routes, set()

    def source_requirements(route):
        return {item.text for item in route.delivery_requirements if item.kind == "source" and private_scope.fullmatch(item.text)}

    contexts = {route.task: list(route.context) for route in routes}
    annotations = set()
    ordered = sorted(routes, key=lambda route: question.find(route.task))
    for route in ordered:
        if route.task not in private_reads:
            continue
        annotations.update(method for method in route.execution_methods if any(
            context != method and (context.rstrip("。.!！?？") == method
                or method.endswith(("。", "!", "！", ".", "?", "？")) and local_sources_only(method)
                and context.startswith(method) and sum(method in spans for spans in excerpts.values()) == 1)
            for context in route.context))
        annotations.update(match["scope"] for context in route.context if (match := _PRIVATE_NAMED_SOURCE.fullmatch(context))
                           and match["scope"] in source_requirements(route))
        annotations.update(item.text for item in route.delivery_requirements if item.kind == "source"
                           and item.text.endswith(("。", "!", "！", ".", "?", "？")) and local_sources_only(item.text)
                           and any(context.startswith(item.text) for context in route.context))
    for preceding, following in zip(ordered, ordered[1:]):
        if (preceding.task not in private_reads or following.need != "project"
                or following.operation not in {None, "read"} or following.output not in {None, "answer"}):
            continue
        start, end = question.find(preceding.task), question.find(following.task)
        if (start < 0 or end < start + len(preceding.task)
                or not _COORDINATED_DOCUMENT_FIELD.fullmatch(question[start + len(preceding.task):end] + following.task)):
            continue
        shared = source_requirements(preceding) & source_requirements(following)
        named = {text for text in contexts[preceding.task] if (match := _PRIVATE_NAMED_SOURCE.fullmatch(text))
                 and match["scope"] in shared}
        if heading := _PRIVATE_NAMED_SOURCE.match(worker_scope(preceding.task)):
            named.add(heading[0])
        own = {match[0] for text in (following.task, *contexts[following.task])
               if (match := _PRIVATE_NAMED_SOURCE.match(worker_scope(text)))}
        if len(named) == 1 and not own - named:
            contexts[following.task].extend(named)
            annotations.update(text for text in named if text in preceding.task and text != preceding.task)
            private_reads.add(following.task)
    if (tail := _VERIFICATION_PURPOSE_TAIL.search(question)) and not any(
            tail["frame"] in text for fragments in excerpts.values() for text in fragments):
        first = next(route.task for route in ordered if route.task in private_reads)
        contexts[first].append(tail["frame"])
    return [route.model_copy(update={"context": list(dict.fromkeys(contexts[route.task]))}) for route in routes], annotations


def shared_private_document(goals):
    """A coordinated read may use one assignment while keeping every goal ID."""
    if not goals or any(goal.need != "project" or goal.operation not in {None, "read"}
                        or goal.output not in {None, "answer"} or goal.depends_on for goal in goals):
        return False
    sources = [{match[0] for text in (worker_scope(goal.text), *goal.worker_context)
                if (match := _PRIVATE_NAMED_SOURCE.match(text))} for goal in goals]
    return len(sources[0]) == 1 and all(source == sources[0] for source in sources)


def _fold_shared_presentation(routes, question):
    """Attach presentation and citation instructions to their declared owners."""
    outcomes = [(index, route) for index, route in enumerate(routes, 1) if route.role == "outcome"]
    if len(outcomes) >= 2 and all(route.output in {None, "answer"}
            and (not route.delivery_target or route.delivery_target.kind == "message") for _, route in outcomes):
        index, last = max(outcomes, key=lambda item: question.find(item[1].task))
        clauses = list(_TABLE_CLAUSE.finditer(_QUOTED.sub(lambda match: "字" * len(match[0]), last.task)))
        for position, clause in enumerate(clauses[1:], 1):
            table = _COMMON_TABLE.fullmatch(clause[0].strip())
            if (not table or table["rows"] is not None and _ordinal_number(table["rows"]) != len(outcomes)
                    or any(not (_DELIVERY_MODIFIER.fullmatch(part[0].strip()) or _TABLE_ROW_CITATION.fullmatch(part[0].strip()))
                           for part in clauses[position + 1:])):
                continue
            # Only a trailing presentation instruction changes ownership; real
            # work, quoted material and saved goal IDs retain their original scope.
            routes = list(routes)
            routes[index - 1] = last.model_copy(update={"task": last.task[:clause.start()].rstrip(" ，,。！？!?；;\n")})
            routes.append(RouteModifier(role="output_requirement", task=last.task[clause.start():],
                                        for_goals=[owner for owner, _ in outcomes]))
            break
    for index, route in enumerate(routes, 1):
        if (not isinstance(route, CurrentRouteGoal) or route.output != "answer"
                or route.delivery_target and route.delivery_target.kind != "message"
                or route.input_refs or route.clarification_inputs or route.source_context or route.context
                or route.required_rows or route.inspection_path or route.analysis_from_conversation or route.source_plan_version_id):
            continue
        owners = set(route.depends_on)
        siblings = {pos: item for pos, item in enumerate(routes, 1) if pos != index and item.role == "outcome"}
        if owners != siblings.keys():
            continue
        if any(item.output not in {None, "answer"} or item.delivery_target and item.delivery_target.kind != "message"
               for item in siblings.values()):
            continue
        if len(owners) == 1 and route.operation in {"read", "compose"} and _ANSWER_CITATION.fullmatch(route.task):
            owner = next(iter(siblings.values()))
            before, match, after = question.rpartition(route.task)
            if (route.need == owner.need == "public_source" and not (route.work_order or owner.work_order)
                    and not owner.depends_on and match and not after.strip("。！! \r\n")
                    and before.rstrip(" \t").endswith(("，", ",", "；", ";", "。", "\n"))
                    and not any(isinstance(item, RouteModifier) and index in item.for_goals for item in routes)):
                normalized = list(routes)
                normalized[index - 1] = RouteModifier(role="citation_requirement", task=route.task, for_goals=list(owners))
                return normalized
        if len(owners) < 2 or route.operation != "compose":
            continue
        clauses = [part[0].strip() for part in _TABLE_CLAUSE.finditer(route.task) if part[0].strip()]
        if not clauses or not (table := _COMMON_TABLE.fullmatch(clauses[0])):
            continue
        if (table["rows"] is not None and _ordinal_number(table["rows"]) != len(owners)
                or any(not (_DELIVERY_MODIFIER.fullmatch(clause) or _TABLE_ROW_CITATION.fullmatch(clause))
                       for clause in clauses[1:])):
            continue
        if any(index in item.depends_on for item in routes if isinstance(item, (CurrentRouteGoal, RouteGoal))):
            continue
        if any(index in item.for_goals and not owners <= set(item.for_goals)
               for item in routes if isinstance(item, RouteModifier)):
            continue
        normalized = list(routes)
        normalized[index - 1] = RouteModifier(role="output_requirement", task=route.task, for_goals=sorted(owners))
        for pos, item in enumerate(routes):
            if isinstance(item, RouteModifier) and index in item.for_goals:
                normalized[pos] = item.model_copy(update={"for_goals": [goal for goal in item.for_goals if goal != index]})
        return normalized
    return routes


def _outcome_routes(routes, question):
    # A standalone execution constraint modifies the sole actual outcome.
    # Keep the authored span and the ordinary coverage and dependency checks.
    constraints = {index for index, route in enumerate(routes, 1) if isinstance(route, CurrentRouteGoal)
                   and not (route.clarification_inputs or route.depends_on or route.required_rows
                            or route.source_context or route.analysis_from_conversation or route.inspection_path
                            or route.source_plan_version_id)
                   and (operation_prohibition(route.task) or _access_limit(route, question))}
    outcomes = [index for index, route in enumerate(routes, 1) if route.role == "outcome" and index not in constraints]
    if (constraints and len(outcomes) == 1
            and all(set(routes[index - 1].context) <= set(routes[outcomes[0] - 1].context) for index in constraints)):
        routes = [RouteModifier(role="execution_method", task=route.task, for_goals=outcomes) if index in constraints else route
                  for index, route in enumerate(routes, 1)]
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


_SUPPLIED_NUMERIC_INPUT = re.compile(r"^[^。！？；;\n]{1,80}(?:如下|分别为)\s*[：:]")
_SUPPLIED_CALCULATION = re.compile(
    r"(?:^|(?<=[。！？!?；;\n]))\s*(?:请\s*)?(?:只|仅)(?:根据|依据|按|用)\s*"
    r"(?:这些|上述|以上|所给|给定|题中)(?:数字|数值|数据)\s*(?:比较|计算|核算|求出)[^。！？!?；;\n]+[。！？!?]?\s*$"
)
_NUMERIC_INPUT_REQUEST = re.compile(r"请|帮我|比较|对比|计算|核算|求出|回答|交付|给出|输出|报告|列出|说明|多少|什么|哪[个项场份组]")


def _fold_supplied_calculation(question, routes):
    """A numeric record is input when the author asks only for its comparison or calculation."""
    if (len(routes) < 2 or not _SUPPLIED_NUMERIC_INPUT.match(question) or _lead_only_boundary(question)
            or declared_goal_count(question, include_references=True)
            or not (calculation := _SUPPLIED_CALCULATION.search(question))):
        return routes
    inputs, result = routes[:-1], routes[-1]
    if (any((route.need, route.output, route.operation) != ("self_contained", "answer", "compute") for route in routes)
            or set(result.depends_on) != set(range(1, len(routes)))
            or calculation[0].strip(" 。！？!?\n\t") not in result.task
            or _NUMERIC_INPUT_REQUEST.search(_QUOTED.sub("", question[:calculation.start()]))):
        return routes
    given = question[:calculation.start()]
    if any(route.task not in given or not re.search(r"\d", route.task)
           or route.context or route.depends_on or route.required_rows or route.clarification_inputs
           or route.delivery_requirements or route.execution_methods or route.source_context
           or route.analysis_from_conversation or route.inspection_path or route.source_plan_version_id
           for route in inputs):
        return routes
    context = list(dict.fromkeys([*(route.task for route in inputs), *result.context]))
    if len({*context, *(item.text for item in result.delivery_requirements), *result.execution_methods}) > 24:
        return routes
    return [result.model_copy(update={"context": context, "depends_on": []})]


def _explicit_registered_specimen_scope(inputs):
    visible = _QUOTED.sub(" ", "\n".join(inputs))
    if _AGGREGATE_ONLY.search(visible) or _SCOPE_EXCEPTION.search(_REGISTERED_SCOPE.sub(" ", visible)):
        return False
    for part in re.split(r"[。！!?？；;\n]", visible):
        for match in _REGISTERED_SCOPE.finditer(part):
            prefix = re.split(r"[，,]", part[:match.start()])[-1]
            if _NEGATED_SCOPE.search(prefix) or _EXAMPLE_OR_CONDITION.search(prefix):
                continue
            if _SCOPE_PREFIX.search(prefix) or _SCOPE_SUFFIX.match(part[match.end():]) or match.group() == part.strip():
                return True
    return False


def _trim_shared_assignment_context(question, routes):
    """Keep the shared method, never a copy of all sibling assignments in each worker's context."""
    roots = [r for r in routes if not r.depends_on]
    if len(roots) < 2 or not roots[0].input_refs or any(
            r.need != "provided_material" or set(r.input_refs) != set(roots[0].input_refs) for r in roots):
        return routes
    shared = set.intersection(*(set(r.context) | set(r.execution_methods) for r in roots))
    for route in routes:
        if route.depends_on:
            shared.difference_update(route.context, route.execution_methods)
    separators = " \t\r\n，。；、！？,:;!?："
    for header in sorted(shared, key=len, reverse=True):
        match = _INDEPENDENT_WORKERS.match(header)
        if not match or _ordinal_number(next(value for value in match.groups() if value)) != len(roots):
            continue
        for block in shared:
            if block == header or block not in question or not block.startswith(header):
                continue
            tail = block[len(header):]
            for root in sorted(roots, key=lambda r: question.find(r.task)):
                tail = tail.lstrip(separators)
                if not tail.startswith(root.task):
                    break
                tail = tail[len(root.task):]
            else:
                if not tail.strip(separators):
                    # The duplicate may be in either annotation field. Preserve its
                    # role and the exact prefix already assigned to every owner.
                    return [r.model_copy(update={
                        key: [header if text == block else text for text in getattr(r, key)]
                        for key in ("context", "execution_methods")}) for r in routes]
    return routes


def _redundant_method_contexts(question, routes):
    """Cover a complete same-owner context/method once, without rewriting either."""
    contexts, methods = {}, {}
    reserved = {route.task for route in routes} | {item.text for route in routes for item in route.delivery_requirements}
    for index, route in enumerate(routes):
        for fragment in route.context:
            contexts.setdefault(fragment, set()).add(index)
        for fragment in route.execution_methods:
            methods.setdefault(fragment, set()).add(index)
    redundant = set()
    for context, owners in contexts.items():
        for method, assigned in methods.items():
            shorter, longer = sorted((context, method), key=len)
            if (owners == assigned and not {context, method} & reserved
                    and all(contexts.get(text, set()) | methods.get(text, set()) == owners for text in (context, method))
                    and shorter != longer and longer.startswith(shorter)
                    and not longer[len(shorter):].strip(" \t\r\n，。；、！？,:;!?：")
                    and context in question and method in question):
                redundant.add(shorter)
    return redundant


def _output_constraint_tail(question, route, span):
    """Credit only the new prohibition after a repeated presentation clause."""
    if (route.output != "answer" or not any(r.kind == "output" and r.text == span for r in route.delivery_requirements)
            or question.count(span) != 1 or question.count(route.task) != 1
            or span not in _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(question))):
        return None
    start = question.index(span) - question.index(route.task)
    if not 0 < start < len(route.task) or route.task[start - 1] not in "，,。；;：:\n" or route.task[-1] not in "。！？!?":
        return None
    tail = span[len(route.task) - start:]
    if operation_prohibition(tail) or re.fullmatch(r"\s*(?:不要|不得|禁止|不)写(?:入)?文件[。！!]?", tail):
        return tail


def _shared_answer_clause(question, span, owners, routes):
    """An explicitly shared method or output can be a whole clause inside one owner's task."""
    if (any(r.output != "answer" or span in r.context for r in owners)
            or not any(span in worker_scope(r.task) for r in owners)):
        return False
    kinds = {item.kind for r in owners for item in r.delivery_requirements if item.text == span}
    if any(span in r.execution_methods for r in owners):
        if kinds or any(r.need != "provided_material" for r in owners):
            return False
    elif kinds != {"output"}:
        return False
    elif len({r.need for r in owners}) == 1:
        if owners[0].need not in {"public_source", "provided_material"}:
            return False
    else:
        # A dependent writer may share the lookup's presentation, never its source permissions.
        sources = {i for i, r in enumerate(routes, 1) if r in owners and r.need == "public_source"}
        if not sources or any(r.need != "public_source" and not (
                r.need == "self_contained" and r.operation == "compose" and set(r.depends_on) == sources)
                for r in owners):
            return False
    before, _, after = question.partition(span)
    separators = "，。；！？,:;!?：\n"
    return (not any(char in separators for char in span[:-1]) and span not in after
            and span in _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(question))
            and (not before.strip() or before.rstrip(" \t\r")[-1] in separators)
            and (not after.strip() or span[-1] in separators or after.lstrip(" \t\r")[0] in separators))
