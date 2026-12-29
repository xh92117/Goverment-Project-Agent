import re

from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError

from app.ndt.delegation import delegation_effect_unknown, delegation_rejection, read_only_handoff
from app.ndt.delivery_goals import worker_scope
from app.ndt.document_acceptance import DOCUMENT_BLOCK as _DOCUMENT_BLOCK
from app.ndt.orchestrator.documents import _DOCUMENT_CLAIM, _DOCUMENT_VERSION_CLAIM, _SAVED_DOCUMENT
from app.ndt.plan_handoff import PlanMissingInput, PlanResumeInput
from app.ndt.planning import PlanConflictError, PlanNotFoundError, bind_plan_reply
from app.ndt.tools import PlanInput
from app.ndt.web_access import answers_clarification, issued_clarification

_PLAN_CLARIFICATION = "ndt_plan_clarification"
_PLAN_REVIEW_PENDING = "ndt_plan_review_pending"


def _plan_clarification_reply(messages, user_index):
    reply = messages[user_index]
    if not reply.id:
        return None
    previous = next((i for i in range(user_index - 1, -1, -1)
                     if isinstance(messages[i], HumanMessage) and not messages[i].name), None)
    if previous is None or (issued := issued_clarification(messages[previous + 1:user_index])) is None:
        return None
    issuer, call, shown = issued
    mark = issuer.additional_kwargs.get(_PLAN_CLARIFICATION)
    if (not isinstance(mark, dict) or mark.get("turn") != messages[previous].id
            or not isinstance(mark.get("plan_id"), str) or not re.fullmatch(r"[a-f0-9]{32}", mark["plan_id"])
            or type(mark.get("revision")) is not int or mark["revision"] < 1
            or not call.get("id") or mark.get("call_id") != call["id"] or shown.id != f"clarification:{call['id']}:assistant"
            or mark.get("question") != call["args"].get("question")
            or not answers_clarification(call["args"].get("question", ""), reply.text, call["args"].get("options", ()))):
        return None
    if "coordination_version" in mark:
        if (type(mark["coordination_version"]) is not int or mark["coordination_version"] != 1
                or not isinstance(mark.get("review_id"), str) or not re.fullmatch(r"[a-f0-9]{64}", mark["review_id"])
                or not isinstance(mark.get("recipient_fields"), list) or not mark["recipient_fields"]):
            return mark, None
        from app.ndt.task_authorization import request_reference
        try:
            reference = request_reference(reply)
        except (TypeError, ValueError):
            return mark, None
        value = worker_scope(reply.text)
        if not value.strip() or len(value) > 2000:
            return mark, None
        return mark, {"value": value, "source_message_id": reference["message_id"],
                      "source_message_sha256": reference["sha256"], "question_message_id": shown.id}
    try:
        answer = PlanResumeInput(node_id=mark.get("node_id"), field=mark.get("field"),
                                 value=worker_scope(reply.text), source_message_id=reply.id)
    except ValidationError:
        return mark, None
    return mark, answer


def _pending_plan_inputs(result):
    if result.get("state") != "blocked" or delegation_effect_unknown(result):
        return ()
    handoff = result.get("handoff") or {}
    return tuple(PlanMissingInput.model_validate(row) for row in handoff.get("missing_inputs", ())
                 if row.get("kind") == "user_input")


def _bind_plan_resume_inputs(action, reply, *, record=None):
    if reply is None or reply[1] is None:
        raise ValueError("Use the authenticated question and its actual user reply before supplying a plan input")
    mark, answer = reply
    if mark.get("coordination_version") == 1:
        if record is None or action.get("resume_plan_id") != mark["plan_id"] or action.get("expected_revision") != mark["revision"]:
            raise ValueError("The coordinated reply must be bound to its saved plan revision")
        answers = bind_plan_reply(record, mark, **answer)
        provided = [PlanResumeInput.model_validate(item) for item in action.get("resume_inputs", ())]
        if provided and {(item.node_id, item.field, item.value) for item in provided} != {(item.node_id, item.field, item.value) for item in answers}:
            raise ValueError("The supplied recipients or values do not match the actual shared reply")
        return {**action, "resume_inputs": [item.model_dump(mode="json") for item in answers],
                "expected_revision": record.revision,
                "retry_nodes": list(dict.fromkeys(item.node_id for item in answers))}
    provided = [PlanResumeInput.model_validate(item) for item in action.get("resume_inputs", ())]
    if (action.get("resume_plan_id") != mark["plan_id"] or action.get("expected_revision") != mark["revision"]
            or len(provided) != 1 or any(item.node_id != answer.node_id or item.field != answer.field or item.value != answer.value
                                        for item in provided)):
        raise ValueError("The supplied plan input must match the authenticated field and exact user reply")
    return {**action, "resume_inputs": [answer.model_dump(mode="json")]}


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
                    or tools - {"ndt_action", "read_dependency", "stage_progress"}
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
            body = (await store.completed_text(saved.plan_id, row["node_id"], reference)).strip()
            # These exact bodies have only read-only project receipts or semantic
            # approval for plain text. None carries a saved document reference.
            if not body or any(pattern.search(body) for pattern in (
                _DOCUMENT_BLOCK, _DOCUMENT_CLAIM, _SAVED_DOCUMENT, _DOCUMENT_VERSION_CLAIM,
            )):
                return None
            bodies.append(body)
        answer = "\n\n".join(dict.fromkeys(bodies))
        return answer if len(answer) <= 12000 else None
    except (KeyError, TypeError, ValueError, PlanConflictError, PlanNotFoundError, PermissionError):
        return None


def _next_plan_review_inspects(review, attempted):
    for node_id, node in review["nodes"].items():
        offset = node.get("next_offset") or 0
        if node.get("complete_text_read") or (review["plan_id"], node_id, offset, review["revision"]) in attempted:
            continue
        yield {"operation": "plan", "inspect_plan_id": review["plan_id"], "inspect_node_id": node_id,
               "inspect_offset": offset, "inspect_answer_sha256": node["answer_sha256"],
               "expected_revision": review["revision"]}


def _scoped_plan_inspect_call(message, review, inspections):
    if not isinstance(message, AIMessage) or message.invalid_tool_calls or len(message.tool_calls) != 1:
        return None
    call = message.tool_calls[0]
    if call["name"] != "ndt_action" or not call.get("id"):
        return None
    try:
        action = PlanInput.model_validate(call["args"].get("action"))
    except ValidationError:
        return None
    if action.inspect_plan_id == review["plan_id"]:
        return next(({**call, "args": {"action": step}} for step in inspections
                     if step["inspect_node_id"] == action.inspect_node_id and step["inspect_offset"] == action.inspect_offset
                     and action.expected_revision in {None, review["revision"]}
                     and action.inspect_answer_sha256 in {None, step["inspect_answer_sha256"]}), None)
    return None
