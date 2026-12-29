"""Bind server-approved work and dependencies to concrete actions."""

import json
import re

from app.ndt.goal_clauses import standard_candidate_group
from app.ndt.goal_scope import (
    _ACCESS_LIMIT,
    _CONVERSATION_REPLY,
    _DOCUMENT_OUTPUTS,
    _DOCUMENT_WRITE_BY_INTENT,
    _FINAL_PRESENTATION,
    _INDEPENDENT_WORKER_QUOTES,
    _INDEPENDENT_WORKERS,
    _PROJECT_REGISTRY,
    _REGISTERED_ITEMS,
    _REGISTRATION,
    _SOURCE_CONTEXT,
    _WORK_STEP,
    USER_SUPPLEMENT,
    _has_scope,
    _lead_only_boundary,
    _ordinal_number,
    worker_scope,
)
from app.ndt.goal_tables import shared_table_requirements
from app.ndt.review_sections import explicitly_requested_section
from app.ndt.roles import EXPERT_DRAFT_KINDS, READ_ONLY_OPERATIONS


def bind_dispatch(goals, action, *, supplements=(), supplement_owners=(), continuations=None, routed=False, failed_research=None,
                  untried_public=(), standalone_rebind=False):
    """Bind direct jobs and persisted plan nodes before their tool call is recorded."""
    operation = action.get("operation")
    nodes = action.get("nodes") if operation == "plan" else [action] if operation in {"delegate", "delegate_temporary"} else []
    if not nodes:
        return action
    if not isinstance(nodes, list) or any(not isinstance(node, dict) for node in nodes):
        raise ValueError("Expected a list of plan nodes")
    by_id = {goal.id: goal for goal in goals}
    shared_tables = shared_table_requirements(goals)
    candidate_group = standard_candidate_group(goals) if routed and operation == "delegate" else None
    private_fragments = set()
    if operation in {"plan", "delegate", "delegate_temporary"}:
        private_context = (item for g in goals for item in g.context if item not in g.worker_context)
        for item in [*(g.text for g in goals), *supplements, *private_context]:
            if boundary := _lead_only_boundary(item):
                private_fragments.update(re.findall(r"[^\s，。；;：:、]+", item[boundary.end():]))
    bound = []
    for node in nodes:
        node = {key: value for key, value in node.items() if key not in {"document_acceptance", "report_source", "dataset_source", "source_plan_version_id", "require_standard_evidence", "worker_step_offset"}}
        task = node.get("task", "")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("A delegation needs a bounded task")
        tools = node.get("tools") or []
        if not isinstance(tools, list) or not all(isinstance(name, str) for name in tools):
            raise ValueError("Expected a list of tool names")
        ids = node.get("user_goal_ids")
        continued = None
        if node.get("research_id"):
            continued = (continuations or {}).get(node["research_id"]) if isinstance(node["research_id"], str) else None
            if not continued:
                raise ValueError("A continued research job needs its authenticated assignment in this turn")
        if not ids:
            ids = list(continued) if continued else [goal.id for goal in goals if len(goals) == 1 or _has_scope(task, goal.text)]
            if not continued and len(ids) != 1:
                raise ValueError("Ambiguous goals require explicit IDs")
        if not ids or not isinstance(ids, list) or not all(isinstance(i, str) and i in by_id for i in ids):
            raise ValueError("A delegation must refer to this turn's goals")
        selected = [by_id[i] for i in dict.fromkeys(ids)]
        context = "\n".join(dict.fromkeys(g.source_context for g in selected if g.source_context
                           and not any(g.source_context in worker_scope(item.text) for item in selected)))
        suffix = _SOURCE_CONTEXT + context if context else ""
        if suffix:
            task = task.removesuffix(suffix)
        if any(g.id not in ids and _has_scope(task, g.text) and not any(_has_scope(own.text, g.text) for own in selected) for g in goals):
            raise ValueError("A work order contains a different, unassigned user goal")
        if continued and set(continued) != set(ids):
            raise ValueError("A continuation cannot change its assigned user goals")
        if any(g.need == "unavailable" for g in selected):
            raise ValueError("This goal is unavailable")
        if operation != "plan" and any(g.operation == "execute_plan" for g in selected):
            raise ValueError("Execute this goal with one bounded plan and its own nodes")
        if any(g.direct for g in selected) and not (operation == "delegate_temporary" or node.get("worker") == "temporary"):
            raise ValueError("A self-contained goal requires a temporary worker")
        if all(g.output and g.operation for g in selected):
            operations = [node.get(name) or [] for name in ("write_operations", "required_operations")]
            if any(not isinstance(group, list) or not all(isinstance(name, str) for name in group) for group in operations):
                raise ValueError("Expected a list of authorized operation names")
            document_writes = {name for group in operations for name in group if name in _DOCUMENT_WRITE_BY_INTENT.values()}
            permitted_writes = {_DOCUMENT_WRITE_BY_INTENT.get(g.operation) for g in selected if g.output in _DOCUMENT_OUTPUTS}
            if document_writes - permitted_writes:
                raise ValueError("The requested document operation does not permit this write")
        research_goals = node.get("research_goals") or []
        scopes = [worker_scope(g.text) for g in selected]
        if not all(scopes):
            raise ValueError("A lead-only note is not a worker assignment")
        extra_inputs = list(dict.fromkeys(value for g in selected for value in g.worker_context))
        for index, item in enumerate(supplements):
            value = worker_scope(item)
            owners = supplement_owners[index] if index < len(supplement_owners) else set()
            if value and (len(goals) == 1 or owners.intersection(ids)):
                extra_inputs.append(value)
        # Shared presentation belongs to the lead. A worker must not treat
        # the absence of its sibling's answer as unfinished work.
        extra_inputs = list(dict.fromkeys(rest for item in extra_inputs if (rest := shared_tables.get(item, item))))
        permitted = scopes + extra_inputs
        if (review_documents := node.get("review_documents")) and isinstance(review_documents, list):
            # A review request can narrow the quality verdict only through the author's
            # exact, explicit heading. The proposed work step cannot narrow it.
            heading = explicitly_requested_section("\n".join(permitted)) if len(selected) == 1 else None
            node["review_documents"] = [
                {**{key: value for key, value in document.items() if key != "section_heading"},
                 **({"section_heading": heading} if heading else {})}
                if isinstance(document, dict) else document for document in review_documents
            ]
        grouped_web = (len(selected) > 1 and all(g.web for g in selected) and not continued
                       and not node.get("write_operations") and set(tools) <= {"web_search", "web_fetch"})
        if not isinstance(research_goals, list) or not all(isinstance(item, str) and item.strip() for item in research_goals):
            raise ValueError("Expected a list of research questions")
        if grouped_web:
            # The parent owns the fields. Preserve a separate local evidence slot for
            # each even when one work order reads a shared source.
            questions = []
            for scope in scopes:
                anchors = [item for item in research_goals if item in scope and len(item) <= 500
                           and sum(item in other for other in scopes) == 1]
                if len(scope) <= 500:
                    questions.append(scope)
                elif len(anchors) == 1:
                    questions.append(anchors[0])
                else:
                    raise ValueError("Provide one short exact research question per long public goal or split the job")
            if len(questions) > 8:
                raise ValueError("Split this research assignment into groups of at most eight goals")
            node = {**node, "research_goals": questions}
            research_goals = questions
        if any(not any(item.strip() in text for text in permitted) for item in research_goals):
            if len(selected) != 1 or len(research_goals) != 1:
                raise ValueError("Extra research goals must come from the assigned user's request")
            # One paraphrased auxiliary question has no independent authority.
            # The ledger already defaults to the bounded job (or its original
            # questions on continuation). Never send an unanchored extension.
            node = {**node, "research_goals": []}
            if not continued and _has_scope(task, selected[0].text):
                task = selected[0].text
        # The user scope and operation grants remain authoritative. A step
        # only describes how to carry out the existing assignment.
        source = "\n".join(scopes)
        scoped_prefix = source + _WORK_STEP
        quoted = task[len(scoped_prefix):] if task.startswith(scoped_prefix) else None
        classified_plan = operation == "plan" and all(g.need != "unclassified" for g in selected)
        canonical_direct = (routed and operation in {"delegate", "delegate_temporary"}
                            and len(selected) == 1 and node.get("user_goal_ids") == [selected[0].id]
                            and (not tools or selected[0].web and set(tools) <= {"web_search", "web_fetch"})
                            and not node.get("write_operations"))
        direct_step = ""
        local_step = routed and operation == "delegate_temporary" and quoted is not None and local_answer_component(selected)
        if local_step and any(item not in goal.worker_context for goal in selected for item in goal.context):
            raise ValueError("A local revision cannot include lead-only context")
        if local_step:
            direct_step = quoted
        if (canonical_direct and len(goals) == 1 and selected[0].web and source == selected[0].text
                and all(item in selected[0].worker_context for item in selected[0].context)
                and all(worker_scope(item) == item for item in supplements)):
            separators = " \t\r\n，,。；;：:！？!?"
            from app.ndt.integrations import _public_urls

            # Without separate research goals, the first assignment becomes
            # the question of record. A proposed section cannot narrow a page
            # the user supplied. Continuations keep their next step.
            if (not continued and selected[0].need == "public_source"
                    and ("web_fetch" in tools or node.get("allow_web") or node.get("web_research_depth") or node.get("research_goals"))
                    and _public_urls("\n".join([*permitted, context]))):
                task, quoted = source, None
            elif quoted is not None:
                direct_step = quoted
            elif (task.startswith(source) and (tail := task[len(source):])
                  and (source[-1] in separators or tail[0] in separators)):
                direct_step = tail.partition(USER_SUPPLEMENT)[0].lstrip(separators)
        if quoted is not None:
            task = quoted.partition(USER_SUPPLEMENT)[0]
        excerpt = len(selected) == 1 and task.strip() in scopes[0]
        includes_scope = all(_has_scope(task, scope) for scope in scopes)
        if not (excerpt or includes_scope or continued or classified_plan):
            # A validated route already owns the complete read-only assignment. Discard an
            # unanchored rewrite; never use it to authorize a new step, tool or side effect.
            original_standalone_task = (standalone_rebind and len(goals) == 1 and selected[0].need == "unclassified"
                                        and operation == "delegate_temporary" and not tools and not any(action.get(field) for field in (
                                            "research_id", "research_goals", "allow_web", "web_research_depth", "write_operations")))
            if not (canonical_direct or local_step or routed and grouped_web or original_standalone_task):
                raise ValueError("Quote the assigned goal in the work order or route a bounded plan")
        if direct_step or ((excerpt or classified_plan or continued) and task.strip() != source):
            step = worker_scope((direct_step or task).partition(USER_SUPPLEMENT)[0]).strip()
            if any(fragment in step and not any(fragment in text for text in permitted) for fragment in private_fragments):
                raise ValueError("A plan step contains lead-only input")
            if any(owners and owners.isdisjoint(ids) and (value := worker_scope(item)) and value not in source and value in step
                   for item, owners in zip(supplements, supplement_owners)):
                raise ValueError("A plan step contains another goal's clarification")
            if step and step != source:
                if operation == "plan":
                    node["worker_step_offset"] = len(source)
                source += _WORK_STEP + step
        task = source
        task += "".join(USER_SUPPLEMENT + text for text in extra_inputs if text not in task)
        task += suffix
        if candidate_group and candidate_group.permits(node, ids):
            target = candidate_group.clause
            task += (f"\n仅在本工单读取同一{candidate_group.scope_name}标准候选。用 {candidate_group.search_tool} 按标准号 "
                     f"{target.standard}、版次 {target.edition} 做目录查询，填写 goal_id={candidate_group.catalog_id}；"
                     "不添加条款或自由文本过滤。若返回 next_cursor，沿原查询取齐候选。"
                     f"目录仅枚举候选编号和标题。随后用 {candidate_group.read_tool} 原样读取这批候选中{target.label}的引用，"
                     "只读所问条款；在 stage_progress 的 knowledge_claims 中绑定它的实际读取编号和逐字引文，"
                     "分别交接目录和这条原文及页码。全程禁止联网。")
        if operation == "delegate_temporary" and local_answer_component(selected) and any(g.depends_on for g in selected):
            dependencies = "\n本工单内部按以下目标依赖顺序完成，保留各目标的结果和最终交付要求：" + json.dumps(
                [{"goal_id": g.id, "depends_on": list(g.depends_on)} for g in selected], ensure_ascii=False)
            task = task.removesuffix(dependencies) + dependencies
        if len(task) > 12000:
            raise ValueError("The bounded delegation is too long; split the work")
        if failed_research and not node.get("write_operations") and not node.get("required_operations") and set(node.get("tools") or ()) <= {"web_search", "web_fetch"}:
            for rid, (failed_ids, failed_task) in failed_research.items():
                if set(ids) != failed_ids:
                    continue
                if operation != "plan" and untried_public:
                    raise ValueError(f"先派发尚未尝试的公开目标 {', '.join(sorted(untried_public))}，再根据已读正文决定是否续查。")
                new_plan_step = classified_plan and (node.get("depends_on") or _WORK_STEP in task and task != failed_task)
                if not new_plan_step and (not node.get("research_id") or node.get("research_id") == rid and task == failed_task):
                    raise ValueError(f"此项目标已有失败回执 {rid}。先处理其他目标并复核已读正文；确有新路径时沿用该 research_id，写明不同的步骤。")
        if operation in {"plan", "delegate"}:
            producers = [g for g in selected if _is_document_producer(g, node, direct=operation == "delegate")]
            if len(producers) > 1:
                raise ValueError("Separate document deliveries into distinct assignments")
            worker = node.get("worker" if operation == "plan" else "expert")
            document_kind = EXPERT_DRAFT_KINDS.get(worker) if isinstance(worker, str) else None
            writes = node.get("required_operations" if operation == "plan" else "write_operations") or ()
            draft_writes = {name for name in _DOCUMENT_WRITE_BY_INTENT.values() if name in writes}
            if draft_writes and any(_document_delivery(g) and g.output == document_kind for g in selected):
                if not producers or draft_writes != {_DOCUMENT_WRITE_BY_INTENT.get(producers[0].operation)}:
                    raise ValueError("Draft write differs from the user's requested document operation")
            if producers:
                g = producers[0]
                node["document_acceptance"] = {"kind": g.output, "intent": g.operation, "required_rows": list(g.required_rows)}
                if getattr(g, "registered_specimen_scope", False):
                    node["document_acceptance"]["registered_specimen_scope"] = True
        bound.append({**node, "user_goal_ids": [g.id for g in selected], "task": task})
    _verify_dispatch_dependencies(by_id, bound, operation=operation, candidate_group=candidate_group)
    return {**action, "nodes": bound} if operation == "plan" else bound[0]


def _document_delivery(goal):
    return goal.output in _DOCUMENT_OUTPUTS and goal.operation in {"preview", *_DOCUMENT_WRITE_BY_INTENT}


def _is_document_producer(goal, node, *, direct=False):
    worker = node.get("expert" if direct else "worker")
    if not _document_delivery(goal) or not isinstance(worker, str) or EXPERT_DRAFT_KINDS.get(worker) != goal.output:
        return False
    if goal.operation == "preview":
        if direct:
            return not node.get("write_operations")
        acceptance = node.get("acceptance", "delivery")
        required = node.get("required_operations") or []
        return acceptance == "delivery" or (acceptance == "ndt_action_verified" and bool(required)
                                            and all(name in READ_ONLY_OPERATIONS for name in required))
    return _DOCUMENT_WRITE_BY_INTENT[goal.operation] in (node.get("write_operations" if direct else "required_operations") or [])


def _independent_worker_count(goals):
    """Keep an explicit worker-count instruction in the authored assignment."""
    instructions = (text for goal in goals for text in (goal.text, *goal.execution_methods, *goal.worker_context))
    return max((_ordinal_number(next(value for value in m.groups() if value)) for text in instructions
                for m in _INDEPENDENT_WORKERS.finditer(_INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(text)))), default=0)


def _parallel_stage(goals, count):
    """Independent workers may start after a common predecessor."""
    groups = {}
    for goal in goals:
        key = frozenset(goal.depends_on)
        groups[key] = groups.get(key, 0) + 1
    return max(groups.values(), default=0) >= count


def _separate_workers(goals):
    return _independent_worker_count(goals) >= 2 or len(goals) > 1 and any(g.work_order for g in goals)


def local_answer_component(goals):
    """One ordinary worker can own a complete local chain without a cross-worker handoff."""
    ids = {goal.id for goal in goals}
    return bool(ids) and not _separate_workers(goals) and all(goal.need in {"self_contained", "provided_material"} and goal.output == "answer"
        and goal.operation in {"read", "compose", "compute"} and set(goal.depends_on) <= ids for goal in goals)


def _requested_project_sources(value):
    visible = _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(value))
    return "\n".join(clause for clause in re.split(r"[，,。；;！？\n]", visible)
                     if not re.match(r"\s*(?:并且?|也)?(?:请)?(?:不要|禁止|不得|无需|勿|不能|不允许|不[查读取访用])", clause))


def project_read_ceiling(text, context=(), *, analysis=False):
    """User-authored source limits are ceilings, not required operations in the plan."""
    if analysis:
        visible = "\n".join(_INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(part)) for part in (text, *context))
        for clause in re.split(r"[。；;，,\n]", visible):
            if (_ACCESS_LIMIT.fullmatch(clause.strip())
                    and re.search(r"SDK|插件|驱动|软件|分析能力", clause, re.I)):
                return {"capabilities"}
        return None
    visible = "\n".join(map(_requested_project_sources, (text, *context)))
    if (re.search(r"(?:仅|只|限)[^\n]{0,12}(?:本|当前)(?:项目|工程)", visible)
            and not re.search(r"软件|SDK|执行环境|分析能力|知识库|标准库|公开网页", visible, re.I)):
        return {"project", "datasets", "dataset", "analyses", "status", "result", "published_results",
                "deliverables", "draft_read", "materials_search", "materials_read"}
    return None


def project_read_operations(text, context=()):
    """Narrow a project lookup to the sources assigned to this worker."""
    task = _requested_project_sources(text)
    shared = "\n".join(map(_requested_project_sources, context))
    visible = task + "\n" + shared
    published = r"已发布(?:的)?(?:分析)?(?:结果|成果|记录|条目)"
    if re.search(r"数据集|原始数据|分析记录|分析结果|成果列表|草稿|知识库|标准库|软件|SDK|执行环境|分析能力", re.sub(published, "", visible), re.I):
        return None
    registry = rf"(?:{_PROJECT_REGISTRY}|项目)\s*(?:{_REGISTERED_ITEMS})?{_REGISTRATION}|{_REGISTRATION}(?:的)?(?:{_REGISTERED_ITEMS}|编号|件)"
    sources = {"project": registry, "published_results": published}
    scope = {key for key, pattern in sources.items() if re.search(pattern, visible)}
    if re.search(registry, shared) and re.search(published, shared):
        # A shared list of permitted sources is a ceiling, not a second assignment.
        own = {key for key, pattern in sources.items() if re.search(pattern, task)}
        if not own and re.search(_REGISTRATION, task):
            own.add("project")
        if own:
            return own
    return scope or None


def independent_answer_plan(goals):
    """Compile explicit read-only branches from the issued goals, without a second tool-selection pass."""
    if not _separate_workers(goals) or len(goals) > 12:
        return None
    by_id = {g.id: g for g in goals}
    nodes = []
    for goal in goals:
        if (goal.output != "answer" or goal.operation not in {"read", "compose", "compute"}
                or (goal.delivery_target or {}).get("kind") == "conversation_file"):
            return None
        # A shared prerequisite does not turn each of its consumers into an aggregator.
        joins = goal.work_order == "final" or (not goal.work_order and len(goal.depends_on) > 1)
        node = {"node_id": goal.id, "worker": "temporary", "role": "汇总复核" if joins else "独立核对",
                "task": worker_scope(goal.text), "user_goal_ids": [goal.id], "review_answer": True,
                "depends_on": list(goal.depends_on), "required_dependency_reads": list(goal.depends_on)}
        inherited = {ref for key in goal.depends_on for ref in by_id[key].input_refs}
        direct = set(goal.input_refs) - inherited
        if (goal.need == "project" and not goal.input_refs
                and (reads := project_read_operations(goal.text, goal.worker_context))):
            node.update(tools=["ndt_action"], required_operations=sorted(reads), acceptance="ndt_action_verified")
        elif goal.need in {"self_contained", "provided_material"}:
            if direct:
                # Mixed direct and inherited inputs need a separately scoped plan.
                if inherited.intersection(goal.input_refs):
                    return None
                node.update(tools=["read_conversation_file"], required_tools=["read_conversation_file"], acceptance="tool_executed")
        else:
            return None
        nodes.append(node)
    return {"operation": "plan", "nodes": nodes}


def final_summary_goal(goals):
    """Publish a single requested, reviewed synthesis that covers every read-only branch."""
    if len(goals) < 3 or not _separate_workers(goals):
        return None
    upstream = {key for g in goals for key in g.depends_on}
    joins = [g for g in goals if g.id not in upstream]
    if len(joins) != 1 or len(joins[0].depends_on) < 2:
        return None
    summary = joins[0]
    for goal in goals:
        if (goal.output != "answer" or goal.need not in {"self_contained", "provided_material", "project"}
                or goal.operation not in {"read", "compute", "compose"}
                or (goal.delivery_target or {}).get("kind") == "conversation_file"):
            return None
        text = _INDEPENDENT_WORKER_QUOTES.sub(" ", "\n".join((worker_scope(goal.text), *goal.worker_context)))
        if goal is summary:
            if (goal.work_order != "final" and not _FINAL_PRESENTATION.search(text)
                    and not _CONVERSATION_REPLY.search(text)):
                return None
        else:
            task = _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(goal.text))
            if (any(item[0] != "source" and item not in summary.delivery_requirements for item in goal.delivery_requirements)
                    or re.search(r"交付|展示|输出|返回|呈现|另附|提供|附上", task)):
                return None
            # An explicitly assigned contributor can list inputs for the final
            # worker. Keep standalone or directly addressed answers separate.
            if re.search(r"列出|给出", task) and (
                    summary.work_order != "final" or goal.work_order != "separate" or goal.id not in summary.depends_on
                    or re.search(r"单独|另行|另外|另(?:列出|给出)|分别|对话|会话|回复|用户|[向给为对]我", task)):
                return None
    return summary


def _verify_dispatch_dependencies(goals, nodes, *, operation, candidate_group=None):
    """A dependent goal may start only through a plan with its required upstream goals."""
    count = _independent_worker_count(goals.values())
    if count >= 2:
        stages = {}
        for node in nodes:
            dependencies = node.get("depends_on") or []
            if not isinstance(dependencies, list) or not all(isinstance(key, str) for key in dependencies):
                raise ValueError("Expected a list of plan node dependencies")
            stages.setdefault(frozenset(dependencies), []).append(set(node["user_goal_ids"]))
        if operation != "plan" or not any(len(group) >= count and len(set().union(*group)) == sum(map(len, group))
                                          for group in stages.values()):
            raise ValueError(f"Use an execution plan with at least {count} independent initial workers in the requested stage")
    assigned = {key for key, goal in goals.items() if goal.work_order}
    if assigned and len(goals) > 1 and (operation != "plan" or any(
            len(node["user_goal_ids"]) != 1 for node in nodes if assigned.intersection(node["user_goal_ids"]))):
        raise ValueError("Use separate plan nodes for the user's assigned workers")
    by_node = {node["node_id"]: node for node in nodes if isinstance(node.get("node_id"), str)}
    for node in nodes:
        required = {upstream for goal_id in node["user_goal_ids"] for upstream in goals[goal_id].depends_on}
        if not required:
            continue
        if operation != "plan":
            if candidate_group and candidate_group.permits(node, node["user_goal_ids"]):
                continue
            if operation == "delegate_temporary" and local_answer_component([goals[key] for key in node["user_goal_ids"]]):
                continue
            raise ValueError("Use an execution plan for a goal with required upstream results")
        seen, supplied = {node.get("node_id")}, set()
        pending = [node]
        while pending:
            current = pending.pop()
            dependencies = current.get("depends_on") or []
            if not isinstance(dependencies, list) or not all(isinstance(key, str) for key in dependencies):
                raise ValueError("Expected a list of plan node dependencies")
            for key in dependencies:
                if key not in seen and key in by_node:
                    seen.add(key)
                    upstream = by_node[key]
                    supplied.update(key for key in upstream["user_goal_ids"] if not _document_delivery(goals[key])
                                    or _is_document_producer(goals[key], upstream))
                    pending.append(upstream)
        if required - supplied or required.intersection(node["user_goal_ids"]):
            raise ValueError("Link each required upstream goal to its dependent plan node")
