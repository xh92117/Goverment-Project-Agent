"""Bind queued effects to the existing task policy and execution receipt."""

import asyncio
import copy
from pathlib import Path

from langchain_core.messages import HumanMessage
from langchain_core.messages.utils import convert_to_messages
from app.ndt.approval_store import ApprovalStore
from app.ndt.json_utils import canonical_json_hash
from app.ndt.models import NdtExecutionSnapshotRow, NdtToolExecutionRow
from app.ndt.services import NdtConflictError, NdtNotFoundError
from app.ndt.software import SoftwareCatalog, SoftwarePreflightRequest
from app.ndt.software_adapters import SOFTWARE_ADAPTERS
from app.ndt.software_runtime import NativeExecutionError, digest
from app.ndt.task_authorization import request_reference, validate_task_policy
from deerflow.persistence.run.sql import RunRepository
from deerflow.runtime.runs.delivery import get_delivery


_COMPUTE_TOOLS = frozenset({"ndt_action", "submit_analysis", "preflight_software", "retry_analysis"})


def compute_capability(request) -> dict:
    """Resolve executable identity without running a plugin or trusting its manifest."""
    denied = {"compute_allowed": False, "effect": "unclassified"}
    if not request.software_version or not request.package_sha256:
        return denied
    try:
        catalog = SoftwareCatalog()
        if isinstance(request, SoftwarePreflightRequest):
            package, package_hash = catalog.get(request.software_id, request.software_version, request.package_sha256)
            operation = catalog.operation(package, request.operation_id)
            adapter = catalog.resolve_operation(package, operation, package_hash)
            if adapter is None:
                return denied
        else:
            package, package_hash, operation, adapter = catalog.resolve_recipe(
                request.recipe_id, request.recipe_version, request.software_version, request.package_sha256)
        registered = [item for items in SOFTWARE_ADAPTERS.values() for item in items]
        allowed = not package.is_plugin and any(adapter is item for item in registered)
        executable_hash = None
        if package.is_plugin:
            program, expected = adapter._program(require_enabled=True)
            executable_hash = digest(program)
            builtin = Path(__file__).resolve().parents[3] / "native" / "ndt_sdk_plugin.py"
            allowed = (executable_hash == expected == digest(builtin)
                       and any((package.software_id, operation.id) == (item.software_id, item.operation_id)
                               for item in registered))
        return {"compute_allowed": allowed, "effect": "local_sdk" if allowed else "unclassified",
                "software_id": package.software_id, "software_version": package.version,
                "package_sha256": package_hash, "operation_id": operation.id, "operation_version": operation.version,
                "adapter_id": adapter.adapter_id, "executor_sha256": executable_hash}
    except (OSError, ValueError, NdtNotFoundError, NdtConflictError, NativeExecutionError):
        return denied


async def capture_task_execution(owner, project_id, request, request_hash):
    """Called inside an admitted tool handler; API clients cannot supply this proof."""
    from app.ndt.approvals import current_approval_runtime, current_tool_execution_id
    runtime = current_approval_runtime.get()
    if runtime is None or runtime.task_policy is None:
        return None
    policy = runtime.task_policy
    scope = policy["scope"]
    call_id = current_tool_execution_id.get()
    if scope["owner"] != owner or scope["project_id"] != project_id or not call_id or "compute" not in policy["effects"]:
        raise NativeExecutionError("execution_authorization_invalid")
    await runtime.execution_identity()
    if await runtime.check_stopped():
        raise NativeExecutionError("execution_authorization_invalid")
    capability = await asyncio.to_thread(compute_capability, request)
    async with runtime.store.sf() as session:
        receipt = await session.get(NdtToolExecutionRow, call_id)
        if (receipt is None or receipt.tool_name not in _COMPUTE_TOOLS or receipt.state != "started"
                or (receipt.owner_user_id, receipt.project_id, receipt.thread_id, receipt.run_id)
                != (owner, project_id, scope["thread_id"], scope["run_id"])):
            raise NativeExecutionError("execution_authorization_invalid")
        proof = {"version": 1, "scope": copy.deepcopy(scope), "policy_sha256": canonical_json_hash(policy),
                 "request_ref": copy.deepcopy(policy["request_ref"]), "call_id": call_id,
                 "arguments_hash": receipt.arguments_hash, "analysis_request_hash": request_hash,
                 "capability": capability}
    # Reuse the durable verifier before enqueue as well as before actual launch.
    await verify_task_execution(runtime.store.sf, proof, owner=owner, project_id=project_id,
                                request=request, request_hash=request_hash)
    return proof


async def verify_inline_compute(request, *, owner, project_id, proof=None):
    """Pin an admitted preflight batch, then recheck before each subprocess."""
    request_hash = canonical_json_hash({"project_id": project_id, **request.model_dump(mode="json")})
    if proof is None:
        return await capture_task_execution(owner, project_id, request, request_hash)
    from app.ndt.approvals import current_approval_runtime
    runtime = current_approval_runtime.get()
    if runtime is None:
        raise NativeExecutionError("execution_authorization_unavailable")
    await runtime.execution_identity()
    await verify_task_execution(runtime.store.sf, proof, owner=owner, project_id=project_id, request=request, request_hash=request_hash)
    return proof


async def verify_task_execution(sf, proof, *, owner, project_id, request, request_hash):
    """Fail closed on missing/changed evidence; never issue or refresh a grant."""
    try:
        if (not isinstance(proof, dict) or set(proof) != {"version", "scope", "policy_sha256", "request_ref",
                "call_id", "arguments_hash", "analysis_request_hash", "capability"}
                or type(proof["version"]) is not int or proof["version"] != 1
                or proof["analysis_request_hash"] != request_hash):
            raise ValueError("Invalid queue proof")
        scope = proof["scope"]
        if not isinstance(scope, dict) or scope.get("owner") != owner or scope.get("project_id") != project_id:
            raise ValueError("Queue scope changed")
        run = await RunRepository(sf).get(scope["run_id"], user_id=owner)
        if (run is None or run["thread_id"] != scope["thread_id"] or run["assistant_id"] != "ndt"
                or run["status"] not in {"pending", "running", "waiting_approval", "success"}):
            raise ValueError("Original run unavailable or stopped")
        delivery = get_delivery(run.get("metadata") or {})
        if delivery and delivery["state"] == "unknown":
            raise ValueError("Original run settlement unknown")
        messages = convert_to_messages(run["kwargs"]["input"]["messages"])
        if len(messages) != 1 or not isinstance(messages[0], HumanMessage) or request_reference(messages[0]) != proof["request_ref"]:
            raise ValueError("Original request changed")
        async with sf() as session:
            snapshot = await session.get(NdtExecutionSnapshotRow, scope["run_id"])
            if (snapshot is None or (snapshot.owner_user_id, snapshot.project_id, snapshot.thread_id)
                    != (owner, project_id, scope["thread_id"]) or snapshot.state == "interrupted"
                    or snapshot.runtime_json.get("stopped")):
                raise ValueError("Original execution stopped")
            policy = validate_task_policy(snapshot.runtime_json.get("task_policy"), owner=owner, project_id=project_id,
                thread_id=scope["thread_id"], run_id=scope["run_id"], request_ref=proof["request_ref"])
            if canonical_json_hash(policy) != proof["policy_sha256"] or "compute" not in policy["effects"]:
                raise ValueError("Original policy changed")
            receipt = await session.get(NdtToolExecutionRow, proof["call_id"])
            if (receipt is None or receipt.tool_name not in _COMPUTE_TOOLS or receipt.state not in {"started", "completed"}
                    or receipt.arguments_hash != proof["arguments_hash"]
                    or (receipt.owner_user_id, receipt.project_id, receipt.thread_id, receipt.run_id)
                    != (owner, project_id, scope["thread_id"], scope["run_id"])):
                raise ValueError("Original execution receipt unavailable")
        principal = policy["principal"]
        if principal["kind"] == "local":
            # Repository and internal-auth helpers have no Gateway app/deps imports.
            from app.gateway.auth.repositories.sqlite import SQLiteUserRepository
            user = await SQLiteUserRepository(sf).get_user_by_id(owner)
            if user is None or user.token_version != principal["token_epoch"]:
                raise ValueError("Execution identity revoked")
        else:
            from app.gateway.internal_auth import check_internal_principal
            check_internal_principal(principal, owner=owner, thread_id=scope["thread_id"])
        if await asyncio.to_thread(compute_capability, request) != proof["capability"]:
            raise ValueError("Executable capability changed")
        if await ApprovalStore(sf, owner=owner, project_id=project_id, thread_id=scope["thread_id"], run_id=scope["run_id"]).execution_stopped():
            raise ValueError("Original execution stopped")
    except Exception as exc:
        raise NativeExecutionError("execution_authorization_unavailable") from exc
