"""Convert at the wire boundary. Stored arguments and receipt hashes stay untouched."""

import json

from pydantic import BaseModel, ValidationError

from app.ndt.kb.runtime import KNOWLEDGE_OPERATIONS
from deerflow.tools.ndt_protocol import EXPERT_NAMES, EXPERT_TOOLS, TOOL_OPERATIONS

# Only the fields listed here belong to the command rather than its request body.
REQUEST_TOOLS = {
    "match_software": (),
    "preflight_software": (),
    "submit_analysis": ("idempotency_key",),
    "calculate_demo": (),
    "check_demo_input": (),
}

PLAN_FIELDS = {
    "create_plan": {"nodes": "nodes", "adopt_completed": "adopt_completed"},
    "inspect_plan": {
        "plan_id": "inspect_plan_id", "node_id": "inspect_node_id", "offset": "inspect_offset",
        "max_chars": "inspect_max_chars", "answer_sha256": "inspect_answer_sha256",
        "expected_revision": "expected_revision", "list_saved": "list_saved",
        "list_offset": "list_offset", "list_limit": "list_limit", "include_completed": "include_completed",
    },
    "resume_plan": {
        "plan_id": "resume_plan_id", "expected_revision": "expected_revision", "retry_nodes": "retry_nodes",
        "reviewed_nodes": "reviewed_nodes", "reviewed_inputs": "reviewed_inputs", "resume_inputs": "resume_inputs",
    },
}


def tool_field_errors(schema, args):
    """Return None for valid input, otherwise expose only declared field paths and error types."""
    try:
        schema.model_validate(args)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
    else:
        return None
    fields = set(schema.model_fields)
    for definition in schema.model_json_schema().get("$defs", {}).values():
        fields.update(definition.get("properties", {}))
    return [{"field": ".".join(str(part) for part in error["loc"] if part in fields or isinstance(part, int)) or "$",
             "type": error["type"]} for error in errors[:4]]


def expert_call_denial(field_errors):
    """Build the audit fields and matching public tool response from one rejection."""
    if field_errors is not None:
        failure = {"error_code": "invalid_tool_arguments", "field_errors": field_errors}
        message = "工具参数有误，请按字段要求更正后再调用。"
    else:
        failure = {"error_code": "permission_denied"}
        message = "本角色无权执行该操作，请交回主智能体分配给对应专家；批准不能扩大角色权限。"
    failure["effect_status"] = "not_started"
    return failure, json.dumps({"state": "failed", **failure, "message": message}, ensure_ascii=False)


def legacy_ndt_action_replay(args):
    """Read an old checkpoint without granting any current tool capability."""
    action = args.get("action")
    return action if isinstance(action, dict) else {}


def _to_internal_op(name):
    if name in KNOWLEDGE_OPERATIONS:
        return name
    return EXPERT_TOOLS[name]


def _to_public_op(op):
    if op in KNOWLEDGE_OPERATIONS:
        return op
    return EXPERT_NAMES[op]


def _map_operations(name, args, convert):
    def mapped(item, key):
        # StructuredTool passes validated nested models, checkpoints pass JSON.
        if isinstance(item, BaseModel):
            item = dict(item)
        if not isinstance(item, dict) or not isinstance(item.get(key, []), list):
            raise ValueError("Invalid operation list for " + name)
        if key not in item:
            return item
        try:
            return {**item, key: [convert(op) for op in item[key]]}
        except (KeyError, TypeError) as exc:
            raise ValueError("Invalid operation name for " + key) from exc

    if name == "delegate_expert":
        return mapped(args, "write_operations")
    if name == "create_plan" and "nodes" in args:
        if not isinstance(args["nodes"], list):
            raise ValueError("Invalid plan nodes")
        return {**args, "nodes": [mapped(node, "required_operations") for node in args["nodes"]]}
    return args


def action_of(call):
    name, args = call.get("name"), call.get("args")
    if not isinstance(args, dict):
        return {}
    if name == "ndt_action":
        return legacy_ndt_action_replay(args)
    if name not in TOOL_OPERATIONS or "operation" in args or "action" in args:
        return {}
    if name in REQUEST_TOOLS:
        body = args.copy()
        args = {key: body.pop(key) for key in REQUEST_TOOLS[name] if key in body}
        args["request"] = body
    elif name in PLAN_FIELDS:
        fields = PLAN_FIELDS[name]
        if args.keys() - fields.keys():
            return {}
        args = {fields[key]: value for key, value in args.items()}
    try:
        args = _map_operations(name, args, _to_internal_op)
    except ValueError:
        return {}
    return {"operation": TOOL_OPERATIONS[name], **args}


def receipt_arguments(call):
    """Preserve pre-rename argument hashes without adding defaults or an operation envelope."""
    if call.get("name") in {"delegate_expert", "create_plan"}:
        action = action_of(call)
        if not action:
            return None
        action.pop("operation")
        return action
    return call.get("args") or {}


def action_call(action, uid, *, legacy=False):
    if legacy:
        return {"name": "ndt_action", "args": {"action": action}, "id": uid}
    args = dict(action)
    op = args.pop("operation")
    if op == "plan":
        name = "resume_plan" if args.get("resume_plan_id") else "create_plan" if args.get("nodes") else "inspect_plan"
        fields = {internal: key for key, internal in PLAN_FIELDS[name].items()}
        if args.keys() - fields.keys():
            raise ValueError("Unexpected fields for " + name)
        args = {fields[key]: value for key, value in args.items()}
    else:
        name = EXPERT_NAMES.get(op, "delegate_expert" if op == "delegate" else op)
        if name in REQUEST_TOOLS:
            body = args.pop("request", None)
            outer = REQUEST_TOOLS[name]
            if not isinstance(body, dict) or args.keys() - set(outer) or body.keys() & {*outer, "action", "operation", "request"}:
                raise ValueError("Unexpected fields for " + name)
            args.update(body)
    return {"name": name, "args": _map_operations(name, args, _to_public_op), "id": uid}


def dispatch_call(ctx, action, uid):
    """Old test/replay clients advertise only the historical tool."""
    return action_call(action, uid, legacy=ctx.legacy_actions)


def proposal_tool(proposal):
    if "action" in proposal["arguments"]:
        return "ndt_action"
    operation = proposal["operation"]
    return EXPERT_NAMES.get(operation, operation)
