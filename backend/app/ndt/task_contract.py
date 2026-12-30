"""Server-owned outcome contract; it describes work and never grants permissions."""

import asyncio
import copy
import json
from dataclasses import asdict, replace

from app.ndt.approval_store import ApprovalConflict
from app.ndt.json_utils import canonical_json_hash


def contract_goals(rows):
    """Decode the immutable v1 goal rows after validate_task_contract has checked the snapshot."""
    from app.ndt.delivery_goals import UserGoal

    sequence_fields = ("input_refs", "clarification_inputs", "required_rows", "context",
                       "depends_on", "worker_context", "execution_methods")
    return tuple(UserGoal(**{**row, **{key: tuple(row[key]) for key in sequence_fields},
        "delivery_requirements": tuple(tuple(item) for item in row["delivery_requirements"])}) for row in rows)


def _seal(value):
    return {**value, "content_hash": canonical_json_hash(value)}


def build_task_contract(policy, *, inputs=(), input_gaps=()):
    identity = {"scope": policy["scope"], "origin_request_ref": policy["request_ref"]}
    value = {"version": 1, "revision": 1, "contract_id": canonical_json_hash(identity),
             **copy.deepcopy(identity), "state": "pending_intake", "goals": [],
             "inputs": {row["input_ref"]: copy.deepcopy(row) for row in inputs},
             "input_gaps": copy.deepcopy(list(input_gaps))}
    return _seal(value)


def validate_task_contract(value, policy):
    if not isinstance(value, dict) or policy is None:
        raise ApprovalConflict("任务合同缺少服务器授权绑定。")
    expected = {"version", "revision", "contract_id", "scope", "origin_request_ref", "state",
                "goals", "inputs", "input_gaps", "content_hash"}
    identity = {"scope": policy["scope"], "origin_request_ref": policy["request_ref"]}
    if (set(value) != expected or type(value.get("version")) is not int or value["version"] != 1
            or type(value.get("revision")) is not int or value["revision"] not in {1, 2}
            or any(value.get(key) != item for key, item in identity.items())
            or value.get("contract_id") != canonical_json_hash(identity)
            or value.get("content_hash") != canonical_json_hash({k: v for k, v in value.items() if k != "content_hash"})
            or value.get("state") != ("pending_intake" if value["revision"] == 1 else "ready")
            or not isinstance(value.get("inputs"), dict) or not isinstance(value.get("goals"), list)
            or not isinstance(value.get("input_gaps"), list)
            or bool(value["goals"]) != (value["state"] == "ready")):
        raise ApprovalConflict("任务合同版本、范围或内容已变化，未继续执行。")
    for ref, source in value["inputs"].items():
        if (not isinstance(source, dict) or source.get("input_ref") != ref
                or source.get("protocol_version") != 1 or source.get("owner") != policy["scope"]["owner"]
                or source.get("thread_id") != policy["scope"]["thread_id"]
                or source.get("request_ref") != policy["request_ref"]):
            raise ApprovalConflict("任务输入引用不属于当前请求。")
    if any(not isinstance(goal, dict) or set(goal.get("input_refs", ())) - value["inputs"].keys()
           for goal in value["goals"]):
        raise ApprovalConflict("任务成果引用了未绑定的输入。")
    return copy.deepcopy(value)


def _contract_goal(goal):
    # Keep the issued representation of pre-assignment contracts unchanged.
    row = asdict(goal)
    if not row["constraints"]:
        del row["constraints"]
    if row["work_order"] is None:
        del row["work_order"]
    return json.loads(json.dumps(row, ensure_ascii=False))


def bind_contract_goals(contract, goals):
    rows = [_contract_goal(goal) for goal in goals]
    if not rows or any(set(row["input_refs"]) - contract["inputs"].keys() for row in rows):
        raise ValueError("Select only input_refs issued for this request")
    if contract["state"] == "ready":
        if rows != contract["goals"]:
            raise ApprovalConflict("已签发的成果合同不能由新工单改写。")
        return contract
    updated = {k: copy.deepcopy(v) for k, v in contract.items() if k != "content_hash"}
    updated.update(revision=2, state="ready", goals=rows)
    return _seal(updated)


def contract_reference(contract):
    return {key: contract[key] for key in ("version", "contract_id", "revision", "content_hash")}


def selected_contract_inputs(contract, goal_ids):
    if contract["state"] != "ready":
        raise ApprovalConflict("尚未签发完整成果合同，不能开始执行。")
    goals = {row["id"]: row for row in contract["goals"]}
    if not goal_ids or set(goal_ids) - goals.keys():
        raise ApprovalConflict("工单缺少当前成果合同中的目标绑定。")
    refs = dict.fromkeys(ref for key in goal_ids for ref in goals[key]["input_refs"])
    return [copy.deepcopy(contract["inputs"][ref]) for ref in refs]


def uses_only_conversation_inputs(contract, goal_ids):
    if not contract or contract["state"] != "ready" or not goal_ids:
        return False
    ids = set(goal_ids)
    goals = [goal for goal in contract["goals"] if goal["id"] in ids]
    return (
        len(goals) == len(ids)
        and all(goal["need"] in {"provided_material", "self_contained"} for goal in goals)
        and any(goal["need"] == "provided_material" and goal["input_refs"] for goal in goals)
    )


def project_read_scope(contract, goal_ids):
    """None means no project-read task. An empty grant permits no project operations."""
    from app.ndt.delivery_goals import project_read_ceiling, project_read_operations

    if not contract or contract["state"] != "ready" or not goal_ids:
        return None
    ids = set(goal_ids)
    goals = [goal for goal in contract["goals"] if goal["id"] in ids]
    if len(goals) != len(ids):
        return set()
    scope = set()
    for goal in goals:
        if goal["operation"] not in {"read", "compute", "compose"}:
            return None
        # File inputs have their own grants. Neither a bound file nor a local
        # companion goal should lift the NDT operation limit of a project read.
        if goal["output"] == "answer" and goal["need"] in {"provided_material", "self_contained"}:
            continue
        if goal["need"] != "project" or goal["output"] not in {"answer", "analysis"}:
            return None
        text, context = goal["text"], goal.get("worker_context", ())
        ceiling = project_read_ceiling(text, context)
        reads = project_read_operations(goal.get("constraints", {}))
        if ceiling and reads - ceiling:
            raise PermissionError("The requested project operations exceed the user's access limit")
        if not reads:
            # A source ceiling cannot grant its whole catalogue. Only an
            # explicit registry-only instruction names a single operation.
            if ceiling != {"project"}:
                return set()
            reads = ceiling
        scope.update(reads)
    return scope or None


def assigned_web_urls(contract, goal_ids):
    """Bound explicit page reads to authored URLs, including after a saved research batch resumes."""
    from app.ndt.delivery_goals import worker_scope
    from app.ndt.integrations import _public_urls

    if not contract or contract["state"] != "ready":
        return None
    ids = set(goal_ids or ())
    assigned = set()
    specified = False
    for goal in contract["goals"]:
        if goal["id"] not in ids and goal["need"] not in {"public_source", "standard"}:
            continue
        text = "\n".join((worker_scope(goal["text"]), goal.get("source_context", ""), *goal.get("worker_context", ())))
        urls = _public_urls(text)
        if urls:
            specified = True
            if goal["id"] in ids:
                assigned.update(urls)
    return assigned if specified else None


async def bind_plan_adoption(control, plan_store, record, goal, *, selection, question_binding=None, reply_proof=None):
    """Persist an authenticated continuation's current goal without adopting old grants."""
    from app.ndt.delivery_goals import takeover_reference
    from app.ndt.planning import bind_plan_reply

    if control.task_contract is None:
        return
    if (plan_store.owner != control.store.owner or plan_store.project_id != control.store.project_id
            or plan_store.thread_id != control.store.thread_id):
        raise ApprovalConflict("计划承接的当前运行范围不一致。")
    fresh = await plan_store.read(record.plan_id)
    if fresh.revision != record.revision:
        raise ApprovalConflict("计划修订已变化，请先重新核对。")
    if selection == "question":
        if not question_binding or not reply_proof:
            raise ApprovalConflict("计划承接缺少真实问题与回复。")
        if question_binding.get("coordination_version") == 1:
            bind_plan_reply(fresh, question_binding, **reply_proof)
        elif (fresh.coordination_contract is not None or question_binding.get("plan_id") != fresh.plan_id
                or question_binding.get("revision") != fresh.revision or not reply_proof.get("source_message_id")
                or not any(row["node_id"] == reply_proof.get("node_id") and any(
                    gap.get("field") == reply_proof.get("field") and gap.get("kind") == "user_input"
                    for gap in (row.get("handoff") or {}).get("missing_inputs", [])) for row in fresh.results)):
            raise ApprovalConflict("旧计划补答没有匹配的真实缺项。")
    else:
        identified, actual_selection = takeover_reference((goal,), fresh.plan_id)
        if identified != goal.id or selection != actual_selection:
            raise ApprovalConflict("当前请求没有明确承接这份计划。")
        if selection != "id":
            recent, more = await plan_store.list(limit=1, offset=0)
            if not recent or recent[0].plan_id != fresh.plan_id or selection == "unique" and more is not None:
                raise ApprovalConflict("无法唯一确定待接续计划。")
    before = control.task_contract
    input_map, node_inputs, inherited = {}, {node["node_id"]: [] for node in fresh.nodes}, []
    origin_ref = (fresh.coordination_contract or {}).get("contract_ref")
    if origin_ref is not None:
        origin = await control.store.read_origin_contract(origin_ref, fresh.origin_thread_id)
        origin_goals = {row["id"]: row for row in origin["goals"]}
        for node in fresh.nodes:
            assigned = node.get("user_goal_ids") or []
            if not assigned or set(assigned) - origin_goals.keys():
                raise ApprovalConflict("原计划节点缺少原合同中的目标归属。")
            node_inputs[node["node_id"]] = list(dict.fromkeys(ref for key in assigned for ref in origin_goals[key]["input_refs"]))
        old_refs = list(dict.fromkeys(ref for refs in node_inputs.values() for ref in refs))
        if old_refs and fresh.origin_thread_id != control.store.thread_id:
            raise ApprovalConflict("原计划附件属于其他会话，请在当前会话明确提供所需材料。")
        if old_refs:
            from app.ndt.conversation_files import conversation_input_binding, describe_conversation_inputs
            for ref in old_refs:
                source = await asyncio.to_thread(conversation_input_binding, owner=control.store.owner,
                    thread_id=fresh.origin_thread_id, input_ref=ref, inputs=origin["inputs"])
                if source["kind"] != "upload":
                    raise ApprovalConflict("原计划的成果输入需要重新核对当前访问资格。")
                rows = await asyncio.to_thread(describe_conversation_inputs, owner=control.store.owner,
                    thread_id=control.store.thread_id, request_ref=before["origin_request_ref"], files=[{"filename": source["filename"]}])
                current = rows[0]
                if any(current[key] != source[key] for key in ("content_hash", "byte_size", "total_chars")):
                    raise ApprovalConflict("原计划附件已变化，未替换为最新内容。")
                input_map[ref] = current["input_ref"]
                inherited.append(current)
        node_inputs = {node_id: [input_map[ref] for ref in refs] for node_id, refs in node_inputs.items()}
    with control.state_lock:
        contract = control.task_contract
        if contract_reference(contract) != contract_reference(before):
            raise ApprovalConflict("当前合同在计划承接期间发生变化。")
        if contract["state"] == "pending_intake":
            if goal.input_refs:
                raise ApprovalConflict("计划承接不能猜测或继承旧输入。")
            if inherited:
                contract = _seal({**{key: value for key, value in contract.items() if key != "content_hash"},
                                  "inputs": {**contract["inputs"], **{item["input_ref"]: item for item in inherited}}})
                goal = replace(goal, input_refs=tuple(item["input_ref"] for item in inherited))
            contract = bind_contract_goals(contract, (goal,))
        elif _contract_goal(goal) not in contract["goals"]:
            raise ApprovalConflict("计划承接缺少当前成果目标。")
        if set(input_map.values()) - set(goal.input_refs):
            raise ApprovalConflict("已签发的当前目标尚未绑定原计划附件，需要明确承接后再继续。")
        adoption = {
            "version": 1, "plan_id": fresh.plan_id, "observed_revision": fresh.revision,
            "scope": {"owner": plan_store.owner, "project_id": plan_store.project_id,
                      "origin_thread_id": fresh.origin_thread_id, "consumer_thread_id": control.store.thread_id},
            "origin_contract_ref": copy.deepcopy((fresh.coordination_contract or {}).get("contract_ref")),
            "definition_hash": canonical_json_hash(fresh.nodes), "current_contract_ref": contract_reference(contract),
            "nodes": {node["node_id"]: {"original_goal_ids": list(node.get("user_goal_ids") or []),
                                       "current_goal_ids": [goal.id], "current_input_refs": node_inputs[node["node_id"]]} for node in fresh.nodes},
            "selection": selection, "inherited_input_refs": input_map,
            **({"question": {"call_id": question_binding.get("call_id"), "revision": question_binding.get("revision"),
                             "source_message_id": reply_proof.get("source_message_id")}} if selection == "question" else {}),
        }
        previous_contract = control.state.get("task_contract")
        previous_adoption = control.state.get("plan_adoptions", {}).get(fresh.plan_id)
        control.state["task_contract"] = contract
        control.state.setdefault("plan_adoptions", {})[fresh.plan_id] = adoption
    try:
        await control.persist()
    except BaseException:
        # A failed save must not leave an in-memory grant for a later retry.
        with control.state_lock:
            if control.state.get("plan_adoptions", {}).get(fresh.plan_id) is adoption:
                if previous_adoption is None:
                    control.state["plan_adoptions"].pop(fresh.plan_id)
                else:
                    control.state["plan_adoptions"][fresh.plan_id] = previous_adoption
                if control.state.get("task_contract") is contract:
                    control.state["task_contract"] = previous_contract
        raise
    return goal


def adopted_plan_goal_ids(control, record, node_id):
    """Resolve current goals only from a current-run server adoption or same-contract plan."""
    contract = control.task_contract
    if contract is None:
        return None
    if contract["state"] != "ready":
        raise ApprovalConflict("计划接续尚未签发当前成果合同。")
    reference = contract_reference(contract)
    definition = next((node for node in record.nodes if node["node_id"] == node_id), None)
    if definition is None:
        raise ApprovalConflict("计划节点不属于已读取的原计划。")
    if (record.coordination_contract or {}).get("contract_ref") == reference:
        goals = list(definition.get("user_goal_ids") or [])
    else:
        with control.state_lock:
            adoption = copy.deepcopy(control.state.get("plan_adoptions", {}).get(record.plan_id))
        if (not isinstance(adoption, dict) or type(adoption.get("version")) is not int or adoption["version"] != 1
                or adoption.get("plan_id") != record.plan_id or type(adoption.get("observed_revision")) is not int
                or not 1 <= adoption["observed_revision"] <= record.revision
                or adoption.get("current_contract_ref") != reference
                or adoption.get("origin_contract_ref") != (record.coordination_contract or {}).get("contract_ref")
                or adoption.get("definition_hash") != canonical_json_hash(record.nodes)
                or adoption.get("scope") != {"owner": control.store.owner, "project_id": control.store.project_id,
                    "origin_thread_id": record.origin_thread_id, "consumer_thread_id": control.store.thread_id}):
            raise ApprovalConflict("旧计划未通过当前运行的明确承接，不能沿用目标编号或授权。")
        mapping = adoption.get("nodes", {}).get(node_id)
        if not isinstance(mapping, dict) or mapping.get("original_goal_ids") != list(definition.get("user_goal_ids") or []):
            raise ApprovalConflict("计划承接的原节点目标已变化。")
        goals = mapping.get("current_goal_ids")
    selected_contract_inputs(contract, goals)
    return list(goals)


def adopted_plan_input_refs(control, record, node_id):
    goals = adopted_plan_goal_ids(control, record, node_id)
    if goals is None:
        return None
    contract = control.task_contract
    allowed = {source["input_ref"] for source in selected_contract_inputs(contract, goals)}
    if (record.coordination_contract or {}).get("contract_ref") == contract_reference(contract):
        return sorted(allowed)
    with control.state_lock:
        refs = copy.deepcopy(control.state["plan_adoptions"][record.plan_id]["nodes"][node_id].get("current_input_refs"))
    if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs) or set(refs) - allowed:
        raise ApprovalConflict("计划节点输入不属于当前承接的精确范围。")
    return refs
