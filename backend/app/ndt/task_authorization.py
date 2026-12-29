"""Server-issued task scope; model choices and runtime settings never issue grants."""

import copy
import re

from langchain_core.messages import HumanMessage

from app.ndt.approval_store import ApprovalConflict
from app.ndt.delivery_goals import local_sources_only
from app.ndt.json_utils import canonical_json_hash

TASK_POLICY_RESERVED_KEYS = frozenset({
    "task_policy", "ndt_task_policy", "ndt_task_authorization", "task_outputs",
    "principal", "token_epoch", "granted_effects", "budget_policy_version",
    "task_contract", "ndt_task_contract", "result_refs", "coordination_contract",
    "ndt_new_run_bundle",
})
_EFFECTS = ("read", "compute", "draft_create", "draft_update_owned", "file_create", "file_update_owned")
_HEX = re.compile(r"[0-9a-f]{64}\Z")


def request_reference(message):
    """Bind the exact normalized human input that the server sends to the graph."""
    if not isinstance(message, HumanMessage) or not isinstance(message.id, str) or not message.id:
        raise ApprovalConflict("任务授权缺少真实用户消息引用。")
    return {"message_id": message.id, "sha256": canonical_json_hash({
        "content": message.content, "files": message.additional_kwargs.get("files", []),
    })}


def _reference_valid(value):
    return (isinstance(value, dict) and set(value) == {"message_id", "sha256"}
            and isinstance(value["message_id"], str) and bool(value["message_id"])
            and isinstance(value["sha256"], str) and _HEX.fullmatch(value["sha256"]) is not None)


def _principal_valid(value):
    if not isinstance(value, dict):
        return False
    if value.get("kind") == "local":
        return (set(value) == {"kind", "token_epoch"}
                and type(value["token_epoch"]) is int and value["token_epoch"] >= 0)
    if value.get("kind") == "internal_channels":
        return (set(value) <= {"kind", "token_epoch", "caller", "ingress"}
                and value.get("caller") == "channels"
                and value.get("ingress") in {"wait", "stream"}
                and isinstance(value.get("token_epoch"), str)
                and _HEX.fullmatch(value["token_epoch"]) is not None)
    return False


def build_task_policy(*, owner, thread_id, project_id, run_id, request_message, principal, preview_only=False):
    """Called only by authenticated ingress with explicit server-owned arguments."""
    policy = {"version": 1, "revision": 1, "budget_policy_version": 1,
              "scope": {"owner": owner, "thread_id": thread_id, "project_id": project_id or "", "run_id": run_id},
              "request_ref": request_reference(request_message), "principal": copy.deepcopy(principal),
              "effects": ["read"] if preview_only is True else list(_EFFECTS), "preview_only": preview_only,
              "local_sources_only": local_sources_only(request_message.text)}
    return validate_task_policy(policy, owner=owner, thread_id=thread_id, project_id=project_id, run_id=run_id)


def validate_task_policy(policy, *, owner, thread_id, project_id, run_id, request_ref=None):
    """Validate trusted persisted state; this function does not authenticate JSON."""
    keys = {"version", "revision", "budget_policy_version", "scope", "request_ref", "principal", "effects", "preview_only", "local_sources_only"}
    scope = {"owner": owner, "thread_id": thread_id, "project_id": project_id or "", "run_id": run_id}
    valid = (isinstance(policy, dict) and set(policy) == keys
             and type(policy.get("version")) is int and policy["version"] == 1
             and type(policy.get("revision")) is int and policy["revision"] == 1
             and type(policy.get("budget_policy_version")) is int and policy["budget_policy_version"] == 1
             and (project_id is None or isinstance(project_id, str))
             and all(isinstance(value, str) and value for key, value in scope.items() if key != "project_id")
             and isinstance(scope["project_id"], str) and policy.get("scope") == scope
             and _reference_valid(policy.get("request_ref")) and _principal_valid(policy.get("principal"))
             and type(policy.get("preview_only")) is bool
             and type(policy.get("local_sources_only")) is bool
             and policy.get("effects") == (["read"] if policy["preview_only"] else list(_EFFECTS)))
    if not valid or request_ref is not None and policy["request_ref"] != request_ref:
        raise ApprovalConflict("任务授权版本、身份或原请求范围不匹配，未继续执行。")
    return copy.deepcopy(policy)


def public_task_policy(policy):
    if policy is None:
        return None
    if not isinstance(policy, dict) or not isinstance(policy.get("scope"), dict):
        raise ApprovalConflict("任务授权记录不可用。")
    scope = policy["scope"]
    checked = validate_task_policy(policy, owner=scope.get("owner"), thread_id=scope.get("thread_id"),
                                   project_id=scope.get("project_id"), run_id=scope.get("run_id"))
    return {"version": checked["version"], "revision": checked["revision"]}
