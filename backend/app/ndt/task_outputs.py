"""Task-owned outputs derived only from scoped, durable native effect receipts."""

import json

from app.ndt.tool_protocol import action_of
from deerflow.tools.ndt_protocol import EXPERT_TOOLS
from app.ndt.conversation_files import conversation_output_from_receipt
from app.ndt.json_utils import canonical_json_hash


def _hash(value):
    return isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdef" for char in value)


def _draft_effect(receipt, store):
    if receipt.get("state") != "completed" or receipt.get("tool_name") not in {"ndt_action", "create_draft", "update_draft"}:
        return None
    native, response = receipt.get("native_action"), receipt.get("response")
    if (not isinstance(native, dict) or native.get("operation") not in {"draft_create", "draft_update"}
            or native.get("state") != "succeeded" or native.get("error_code")
            or not isinstance(response, dict) or response.get("type") != "tool" or response.get("status") != "success"
            or response.get("name") != receipt["tool_name"]
            or EXPERT_TOOLS.get(receipt["tool_name"], native["operation"]) != native["operation"] or (response.get("additional_kwargs") or {}).get("error")):
        return None
    call_id = receipt["call_id"]
    if canonical_json_hash([store.run_id, receipt["phase_id"], response.get("tool_call_id")]) != call_id:
        return None
    try:
        payload = response.get("content")
        payload = json.loads(payload) if isinstance(payload, str) else payload
        if (not isinstance(payload, dict) or payload.get("state") != "succeeded" or payload.get("error_code")
                or payload.get("effect_status") in {"unknown", "not_started"}
                or payload.get("action_id") != native.get("action_id")
                or native.get("action_id") != canonical_json_hash([call_id, "ndt_action"])):
            return None
        data, refs = payload.get("data"), native.get("references")
        if (not isinstance(data, dict) or not isinstance(refs, dict) or data.get("audit_only")
                or data.get("project_id") != store.project_id or not isinstance(data.get("deliverable_id"), str)
                or not data["deliverable_id"] or type(data.get("version")) is not int or data["version"] < 1
                or not _hash(data.get("content_hash"))
                or any(refs.get(key) != data[key] for key in ("deliverable_id", "version", "content_hash"))):
            return None
        return {"id": data["deliverable_id"], "version": data["version"], "content_hash": data["content_hash"],
                "operation": native["operation"], "created": refs.get("creation_outcome") == "created"}
    except (KeyError, TypeError, ValueError):
        return None


async def task_owned_draft(store, binding):
    """Require an actual in-task create and every subsequent version up to now."""
    if not isinstance(binding, dict) or any(binding.get(key) != getattr(store, key) for key in ("owner", "thread_id", "project_id")):
        return False
    if "run_id" in binding and binding["run_id"] != store.run_id:
        return False
    draft = binding.get("draft")
    if (not isinstance(draft, dict) or not isinstance(draft.get("id"), str) or not draft["id"]
            or type(draft.get("version")) is not int or draft["version"] < 1 or not _hash(draft.get("content_hash"))):
        return False
    versions, created = {}, False
    for receipt in await store.effect_receipts():
        effect = _draft_effect(receipt, store)
        if effect is None or effect["id"] != draft["id"]:
            continue
        version, content_hash = effect["version"], effect["content_hash"]
        if version in versions and versions[version] != content_hash:
            return False
        if effect["operation"] == "draft_create":
            if version == 1 and effect["created"]:
                created = True
            else:
                continue
        versions[version] = content_hash
    return (created and len(versions) == draft["version"] and set(versions) == set(range(1, draft["version"] + 1))
            and versions.get(draft["version"]) == draft["content_hash"])


async def task_conversation_outputs(store):
    """Return only the latest fully linked versions of files created in this run."""
    current, rejected = {}, set()
    for receipt in await store.effect_receipts():
        proof = conversation_output_from_receipt(receipt, owner=store.owner, thread_id=store.thread_id,
            project_id=store.project_id, run_id=store.run_id, phase_id=receipt["phase_id"], call_id=receipt["call_id"])
        if proof is None:
            continue
        ref = proof["output_ref"]
        if ref in rejected:
            continue
        previous = current.get(ref)
        if previous is None:
            if (proof["before_version"] != "absent" or proof["creator_phase_id"] != proof["writer_phase_id"]
                    or proof["creating_call_id"] != proof["call_id"] or not proof["created_in_task"]):
                rejected.add(ref)
                continue
        elif (proof["before_version"] != previous["after_version"]
                or proof["creating_call_id"] != previous["creating_call_id"] or not proof["created_in_task"]):
            rejected.add(ref)
            continue
        current[ref] = proof
    return [proof for ref, proof in current.items() if ref not in rejected]


def stable_effect_key(call, binding, original_goal_ids=()):
    """Identify server-bound effect slots; unsupported writes have no replay key."""
    if not isinstance(call, dict) or not isinstance(binding, dict):
        return None
    scope = [binding.get(key) for key in ("owner", "thread_id", "project_id", "run_id")]
    if any(not isinstance(value, str) for value in scope) or not scope[0] or not scope[1] or not scope[3]:
        return None
    action = action_of(call)
    if not isinstance(action, dict) or action.get("operation") != binding.get("operation"):
        return None
    operation = action["operation"]
    if operation == "draft_create":
        draft = action.get("draft") or {}
        kind = draft.get("kind")
        if kind not in {"plan", "report"} or any(not isinstance(goal, str) or not goal for goal in original_goal_ids):
            return None
        return canonical_json_hash([*scope, operation, sorted(set(original_goal_ids)), kind])
    if operation == "draft_update":
        draft = binding.get("draft") or {}
        resource = draft.get("id")
        if not isinstance(resource, str) or not resource or action.get("deliverable_id") != resource:
            return None
        return canonical_json_hash([*scope, operation, resource])
    return None
