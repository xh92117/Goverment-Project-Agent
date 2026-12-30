"""Request-local delegation deduplication and server-owned execution receipts."""

import asyncio
import copy
import json
import threading
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import contextmanager, nullcontext
from typing import Any

from deerflow.tools.ndt_protocol import EXPERT_TOOLS, LEAD_MESSAGES, NATIVE_MESSAGES
from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.access_sop import STANDARD_SEARCH_OPERATIONS
from app.ndt.roles import PUBLIC_STANDARDS_LOOKUP, READ_ONLY_OPERATIONS
from deerflow.tools.builtins.task_tool import _summarize_usage


def delegation_effect_unknown(*packets):
    """Check the result, its receipt, and any nested per-action effects."""
    for packet in packets:
        if not isinstance(packet, dict):
            continue
        if packet.get("cleanup_incomplete") or packet.get("effect_status") == "unknown":
            return True
        if delegation_effect_unknown(packet.get("data"), packet.get("delegation_receipt")):
            return True
        if any(delegation_effect_unknown(action, action.get("output_refs"))
               for action in packet.get("actions", []) if isinstance(action, dict)):
            return True
    return False


def delegation_rejection(data, receipt):
    """Return a blocking outcome that takes precedence over an executor exit."""
    if delegation_effect_unknown(data, receipt):
        return "unknown_mutation_requires_recovery"
    if data.get("stage_outcome") in {"partial", "blocked", "stopped"}:
        return "expert_stage_" + data["stage_outcome"]
    verification = (receipt.get("verification") or {}).get("status")
    actions = receipt.get("actions", [])
    if verification == "action_failed" and recovered_read_failures(actions):
        return None  # A later successful read still requires lead review.
    if verification in {"action_failed", "action_incomplete", "execution_failed", "waiting_approval"}:
        return verification
    if any(action.get("state") not in {"succeeded"}
           for action in actions if isinstance(action, dict)):
        return None if recovered_draft_validation_failures(actions) or recovered_read_failures(actions) else "action_incomplete"
    return None


def read_only_handoff(data, receipt):
    """Only observed reads and orchestration messages are safe to replay or partially deliver."""
    read_tools = {"ndt_action", *(name for name, op in EXPERT_TOOLS.items() if op in READ_ONLY_OPERATIONS), "stage_progress", "research_progress", "web_search", "web_fetch",
                  "read_tool_output", "read_dependency", "memory_search", "memory_get", "read_file", "ls", "glob", "grep", "tool_search",
                  "read_conversation_file", "list_conversation_files", *READ_ONLY_OPERATIONS}
    observed = set(receipt.get("tool_calls", {}).get("by_name", {})) | set(receipt.get("tool_results", {}).get("by_name", {}))
    return (data.get("execution_status") != "waiting_approval" and receipt.get("execution_status") != "waiting_approval"
            and data.get("stage_outcome") != "stopped" and not delegation_effect_unknown(data, receipt)
            and not data.get("execution_authorizations") and not receipt.get("tool_calls", {}).get("mcp")
            and (receipt.get("verification") or {}).get("status") != "waiting_approval"
            and all(action.get("operation") in READ_ONLY_OPERATIONS for action in receipt.get("actions", []))
            and observed <= read_tools)


def _needs_fresh_read(result, receipt):
    """Only replay sources the handoff path actually version-checks on every call."""
    from app.ndt.kb.access_sop import STANDARD_READ_OPERATIONS

    actions = receipt.get("actions") or []
    observed = set((receipt.get("tool_calls") or {}).get("by_name", {})) | set((receipt.get("tool_results") or {}).get("by_name", {}))
    observed -= {"stage_progress", "research_progress"}
    if actions:
        observed -= NATIVE_MESSAGES  # The audited operations describe the actual reads.
    observed.update(action.get("operation") for action in actions)
    if (result.get("knowledge_evidence") or {}).get("status") == "available":
        observed -= {"read_public_evidence", "read_private_evidence", "evidence", *STANDARD_READ_OPERATIONS}
    return bool(observed)


def executable_plan_call(action):
    return (action.get("operation") == "plan" and not action.get("inspect_plan_id")
            and not action.get("list_saved") and bool(action.get("nodes") or action.get("resume_plan_id")))


def project_handoff_messages(messages, *, result_refs=None):
    """Model-only receipt view; never mutate persisted messages or business data."""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    # Only the current tool batch exposes requested plan pages. Named server
    # review instructions may follow it; they do not turn those pages into history.
    boundary = max((i for i, message in enumerate(messages)
                    if isinstance(message, AIMessage) or isinstance(message, HumanMessage) and not message.name), default=-1)

    def project(packet, *, current_plan_page=False):
        if not isinstance(packet, dict):
            return False
        changed = False
        if isinstance(packet.get("delivery_ref"), dict) and not current_plan_page:
            handoff = packet.get("expert_handoff")
            summary = str((handoff or {}).get("summary") or packet.get("result_summary") or
                          "完整成果已保存；请按交付引用读取并复核正文。")[:1000]
            packet.update(answer=summary, answer_truncated=True, body_access="inspect_plan")
            packet.pop("document_body", None)
            packet.pop("result_body", None)
            if isinstance(handoff, dict):
                handoff.update(summary=summary, summary_truncated=True)
            changed = True
        if packet.get("result_ref") is not None:
            try:
                if result_refs is None:
                    raise PermissionError("Current execution has not validated this reference")
                view = result_refs.projection(packet["result_ref"])
            except (PermissionError, ValueError, KeyError):
                view = {"summary": "此成果引用当前不可读取，需要重新核对原成果。", "review": {"decision": "unavailable"}}
            packet["answer"] = view["summary"]
            packet["result_review"] = view["review"]
            packet.pop("document_body", None)
            packet.pop("result_body", None)
            handoff = packet.get("expert_handoff")
            if isinstance(handoff, dict):
                handoff["summary"] = view["summary"]
                handoff["summary_access"] = "via_reviewed_answer" if view["review"].get("decision") == "accepted" else "available"
            changed = True
        evidence = packet.get("knowledge_evidence")
        if isinstance(evidence, dict) and evidence.get("schema_version") == "ndt-knowledge-handoff-v2" and "_review_snapshot" in evidence:
            evidence.pop("_review_snapshot")
            changed = True
        receipt = packet.get("delegation_receipt")
        if isinstance(receipt, dict) and receipt.get("schema_version") == "ndt-delegation-receipt-v1":
            for key in ("timing_ms", "usage", "task_fingerprint", "tool_calls", "tool_results"):
                receipt.pop(key, None)
            for action in receipt.get("actions", []):
                action.pop("elapsed_ms", None)
                refs = action.get("output_refs", {})
                # The evidence pack retains live status; detailed observations
                # remain in the original receipt for authorization and audit.
                refs.pop("evidence_statuses", None)
                if action.get("operation") in STANDARD_SEARCH_OPERATIONS | {PUBLIC_STANDARDS_LOOKUP, "search"}:
                    refs.pop("evidence", None)
            receipt["model_view"] = "execution_and_references; full audit retained"
            changed = True
        changed = project(packet.get("data"), current_plan_page=current_plan_page) or changed
        for node in packet.get("nodes", []):
            changed = project(node) or changed
        selected = packet.get("selected_node")
        if isinstance(selected, dict):
            page = selected.get("delivery_page") or {}
            changed = project(selected.get("result"), current_plan_page=current_plan_page and page.get("available") is True) or changed
        return changed

    result = []
    for index, message in enumerate(messages):
        if isinstance(message, ToolMessage) and message.name == "read_result" and isinstance(message.content, str):
            try:
                if result_refs is None:
                    raise PermissionError("Current execution has not validated this reference")
                page = json.loads(message.content)
                view = result_refs.projection(page["reference"], read_id=page.get("read_id"))
                if view["review"] and not view["current_unreviewed_page"]:
                    message = message.model_copy(update={"content": json.dumps({
                        "reference": page["reference"], "offset": page.get("offset"), "next_offset": page.get("next_offset"),
                        "review": view["review"], "summary": view["summary"], "body_access": "read_result"}, ensure_ascii=False)})
            except (PermissionError, ValueError, KeyError, TypeError):
                message = message.model_copy(update={"content": json.dumps({"status": "unavailable", "content": ""})})
        if isinstance(message, ToolMessage) and message.name in LEAD_MESSAGES and isinstance(message.content, str):
            try:
                packet = json.loads(message.content)
                if project(packet, current_plan_page=index > boundary):
                    content = json.dumps(packet, ensure_ascii=False, separators=(",", ":"))
                    if content != message.content:
                        message = message.model_copy(update={"content": content})
            except (ValueError, TypeError):
                pass
        result.append(message)
    return result

_OUTPUT_REFERENCE_KEYS = {
    "standard_candidate_page",
    "document_rejection",
    "recoverable_draft_validation",
    "registered_method",
    "registered_method_origin",
    "analysis_available",
    "analysis_id",
    "attempt_id",
    "content_hash",
    "content_sha256",
    "dataset_id",
    "dataset_version",
    "raw_sha256",
    "source_plan_version_id",
    "demo_result_id",
    "demo_rows_range",
    "report_table_sha256",
    "deliverable_id",
    "deliverable_kind",
    "deliverable_title",
    "draft_read_pinned",
    "draft_read_range",
    "version_id",
    "report_review",
    "report_rejection",
    "evidence",
    "evidence_ref_id",
    "evidence_statuses",
    "effect_status",
    "material",
    "operation_id",
    "operation_version",
    "output_sha256",
    "package_sha256",
    "published_result_id",
    "published_result_ids",
    "recipe_id",
    "recipe_version",
    "result_id",
    "software_id",
    "software_version",
    "sop_version",
    "standard_generations",
    "version",
}


class InvalidToolSelection(PermissionError):
    """A catalog selection error, before any worker or domain operation starts."""

    def __init__(self, available_tools):
        super().__init__("Select tools from the current worker catalog")
        self.data = {"reason": "invalid_tool_selection", "effect_status": "not_started",
                     "available_tools": sorted(available_tools),
                     "message": "工具名称不在当前目录中；尚未执行资料读取，不能据此判断文件权限。请按本次工具目录选择具体的项目读取工具。"}


class DelegationExecutionError(RuntimeError):
    """An executor failure with a safe server-generated receipt."""

    def __init__(self, message: str, receipt: dict[str, Any]) -> None:
        super().__init__(message)
        self.receipt = receipt


class DelegationState:
    """Request-local mutation generation shared by all worker event loops."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._revision = 0
        self._mutations = 0

    def snapshot(self) -> tuple[int, bool]:
        with self._lock:
            return self._revision, bool(self._mutations)

    @contextmanager
    def cache_guard(self, revision: int):
        # No await while holding this lock: cache admission and mutation
        # admission have one linearization point across worker threads.
        with self._lock:
            yield self._revision == revision and self._mutations == 0

    def begin_mutation(self) -> None:
        with self._lock:
            self._revision += 1
            self._mutations += 1

    def finish_mutation(self) -> None:
        with self._lock:
            self._revision += 1
            self._mutations -= 1


def delegation_fingerprint(
    *,
    owner: str,
    thread_id: str,
    project_id: str | None,
    expert: str,
    task: str,
    role: str | None,
    tool_names: tuple[str, ...],
    allow_web: bool,
    web_research_depth: str | None,
    research_goals: tuple[str, ...],
    conversation_inputs: dict[str, Any] | None,
    state_revision: int,
    write_operations: tuple[str, ...] = (),
    document_acceptance: dict[str, Any] | None = None,
) -> str:
    """Hash the exact effective assignment without exposing it in a receipt."""
    payload = {
        "owner": owner,
        "thread_id": thread_id,
        "project_id": project_id,
        "expert": expert,
        "task": task.strip(),
        "role": role.strip() if isinstance(role, str) else role,
        "tool_names": sorted(set(tool_names)),
        "allow_web": allow_web,
        "web_research_depth": web_research_depth,
        "research_goals": list(research_goals),
        "conversation_inputs": conversation_inputs,
        "state_revision": state_revision,
    }
    if write_operations:
        payload["write_operations"] = sorted(set(write_operations))
    if document_acceptance is not None:
        payload["document_acceptance"] = document_acceptance
    return canonical_json_hash(payload)


class DelegationRegistry:
    """Join or reuse identical new assignments within one orchestrator run."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._tasks: dict[str, asyncio.Task[dict[str, Any]]] = {}

    async def run(self, fingerprint: str, factory: Callable[[], Awaitable[dict[str, Any]]], *,
                  state: DelegationState | None = None, state_revision: int = 0, resume_phase_id: str | None = None) -> dict[str, Any]:
        async with self._lock:
            with state.cache_guard(state_revision) if state is not None else nullcontext(True) as cacheable:
                task = self._tasks.get(fingerprint) if cacheable else None
                if resume_phase_id and task and task.done() and not task.cancelled() and task.exception() is None:
                    paused = task.result()
                    if (paused.get("execution_status") == "waiting_approval"
                            and (paused.get("delegation_receipt") or {}).get("delegation_id") == resume_phase_id):
                        task = None  # Only the original authorized checkpoint replaces a cached pause.
                created = task is None
                if task is None:
                    task = asyncio.create_task(factory())
                    if cacheable:
                        self._tasks[fingerprint] = task

        try:
            result = await task if created else await asyncio.shield(task)
        except DelegationExecutionError as exc:
            if created and read_only_handoff({}, exc.receipt):
                await self._discard(fingerprint, task)
            raise
        except BaseException:
            if created:
                await self._discard(fingerprint, task)
            raise

        receipt = result.get("delegation_receipt") or {}
        rejected = result.get("execution_status") != "completed" or delegation_rejection(result, receipt)
        # A completed observation describes the source at the time of the read.
        # In-flight readers can join it. A later call needs its own observation.
        if created and read_only_handoff(result, receipt) and (rejected or _needs_fresh_read(result, receipt)):
            await self._discard(fingerprint, task)

        copied = copy.deepcopy(result)
        receipt = copied.get("delegation_receipt")
        if isinstance(receipt, dict):
            receipt["reused"] = not created
            if not created:
                receipt["reused_from"] = receipt.get("delegation_id")
        return copied

    async def _discard(self, fingerprint: str, task: asyncio.Task[dict[str, Any]]) -> None:
        async with self._lock:
            if self._tasks.get(fingerprint) is task:
                self._tasks.pop(fingerprint, None)


class DelegationTrace:
    """Collect trusted NDT action outcomes produced inside one worker."""

    def __init__(self, delegation_id: str) -> None:
        self.delegation_id = delegation_id
        self._actions: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def record(self, *, action_id: str, operation: str, state: str, error_code: str | None, references: dict[str, Any], elapsed_ms: int) -> None:
        entry = {
            "action_id": action_id,
            "operation": operation,
            "state": state,
            "error_code": error_code,
            "elapsed_ms": elapsed_ms,
            "output_refs": {key: copy.deepcopy(value) for key, value in references.items() if key in _OUTPUT_REFERENCE_KEYS},
        }
        with self._lock:
            previous = next((index for index, action in enumerate(self._actions) if action["action_id"] == action_id), None)
            if previous is None:
                self._actions.append(entry)
            else:
                self._actions[previous] = entry

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._actions)


def trace_from_runtime(runtime: Any) -> DelegationTrace | None:
    context = getattr(runtime, "context", None)
    trace = context.get("ndt_delegation_trace") if isinstance(context, dict) else None
    return trace if isinstance(trace, DelegationTrace) else None


def recovered_read_failures(actions: list[dict[str, Any]]) -> bool:
    """Later successful reads permit review, never prove the failed resource resolved."""
    succeeded = set()
    recovered = False
    for action in reversed(actions):
        operation, state = action.get("operation"), action.get("state")
        if state == "succeeded":
            succeeded.add(operation)
        elif (state in {"blocked", "failed", "interrupted"} and operation in READ_ONLY_OPERATIONS
              and operation in succeeded and action.get("output_refs", {}).get("effect_status") != "unknown"):
            recovered = True
        else:
            return False
    return recovered


def recovered_draft_validation_failures(actions: list[dict[str, Any]]) -> bool:
    """Keep rejected candidates in audit while recognizing a later verified write."""
    writes = set()
    recovered = False
    for action in reversed(actions):
        op, state = action.get("operation"), action.get("state")
        refs = action.get("output_refs") or {}
        if state == "succeeded":
            if (op in {"draft_create", "draft_update"} and refs.get("deliverable_kind") == "plan"
                    and refs.get("deliverable_id") and refs.get("version_id") and refs.get("content_hash")):
                writes.add((op, refs.get("deliverable_id") if op == "draft_update" else None))
        elif (state == "failed" and refs.get("recoverable_draft_validation") is True
              and refs.get("effect_status") == "not_started" and refs.get("deliverable_kind") == "plan"
              and (op, refs.get("deliverable_id")) in writes):
            recovered = True
        else:
            return False
    return recovered


def build_delegation_receipt(
    *,
    delegation_id: str,
    fingerprint: str,
    expert: str,
    role: str | None,
    execution_status: str,
    trace: DelegationTrace,
    ai_messages: list[dict[str, Any]],
    tool_results: list[dict[str, Any]],
    usage_records: list[dict[str, Any]],
    queue_ms: int,
    execution_ms: int,
    cleanup_ms: int,
    elapsed_ms: int,
    web_enabled: bool,
    call_stats: dict[str, int] | None = None,
    mcp_tool_names: set[str] | None = None,
) -> dict[str, Any]:
    calls = [
        call
        for message in ai_messages
        for call in message.get("tool_calls", [])
        if isinstance(call, dict) and isinstance(call.get("name"), str)
    ]
    tool_names = Counter(call["name"] for call in calls)
    external_calls = sorted(tool_names.keys() & (mcp_tool_names or set()))
    names_by_id = {call["id"]: call["name"] for call in calls if isinstance(call.get("id"), str)}
    succeeded_ids = {
        item.get("tool_call_id")
        for item in tool_results
        if item.get("succeeded") is True and isinstance(item.get("tool_call_id"), str)
    }
    failed_ids = {
        item.get("tool_call_id")
        for item in tool_results
        if item.get("succeeded") is False and isinstance(item.get("tool_call_id"), str)
    }
    succeeded_names = Counter(names_by_id[call_id] for call_id in succeeded_ids - failed_ids if call_id in names_by_id)
    failed_names = Counter(names_by_id[call_id] for call_id in failed_ids if call_id in names_by_id)
    actions = trace.snapshot()
    reported_usage_calls = len(usage_records)
    model_responses = call_stats["model_responses"] if call_stats is not None else len(ai_messages)
    model_attempts = call_stats["model_attempts"] if call_stats is not None else model_responses
    model_errors = call_stats["model_errors"] if call_stats is not None else 0
    input_tokens = sum(int(record.get("input_tokens", 0) or 0) for record in usage_records)
    output_tokens = sum(int(record.get("output_tokens", 0) or 0) for record in usage_records)
    total_tokens = sum(
        int(record.get("total_tokens", 0) or 0)
        or int(record.get("input_tokens", 0) or 0) + int(record.get("output_tokens", 0) or 0)
        for record in usage_records
    )

    if execution_status == "waiting_approval":
        verification_status = "waiting_approval"
    elif execution_status != "completed":
        verification_status = "execution_failed"
    elif recovered_read_failures(actions):
        # Keep the full audit. A lead checks whether the successful read answers
        # the assignment; rerunning the whole worker cannot establish that.
        verification_status = "lead_review_required"
    elif recovered_draft_validation_failures(actions):
        verification_status = "lead_review_required" if web_enabled else "tool_verified"
    elif any(action["state"] in {"blocked", "failed", "interrupted"} for action in actions):
        verification_status = "action_failed"
    elif any(action["state"] != "succeeded" for action in actions):
        verification_status = "action_incomplete"
    elif web_enabled:
        verification_status = "lead_review_required"
    elif actions:
        verification_status = "tool_verified"
    else:
        verification_status = "unverified_text"

    return {
        "schema_version": "ndt-delegation-receipt-v1",
        "delegation_id": delegation_id,
        "task_fingerprint": fingerprint,
        "expert": expert,
        **({"role": role} if role else {}),
        "execution_status": execution_status,
        "reused": False,
        "timing_ms": {"queue": queue_ms, "execution": execution_ms, "cleanup": cleanup_ms, "elapsed": elapsed_ms},
        "usage": {
            "model_attempts": model_attempts,
            "model_responses": model_responses,
            "model_errors": model_errors,
            "reported_usage_calls": reported_usage_calls,
            "unknown_usage_calls": call_stats["unknown_usage_calls"] if call_stats is not None else max(0, model_attempts - reported_usage_calls),
            "count_source": "callback" if call_stats is not None else "message_fallback",
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "by_model": (_summarize_usage(usage_records) or {}).get("by_model", {}),
        },
        "tool_calls": {"total": sum(tool_names.values()), "by_name": dict(sorted(tool_names.items())),
                       **({"mcp": external_calls} if external_calls else {})},
        "tool_results": {
            "succeeded": sum(succeeded_names.values()),
            "failed": sum(failed_names.values()),
            "by_name": dict(sorted(succeeded_names.items())),
            "failed_by_name": dict(sorted(failed_names.items())),
        },
        "actions": actions,
        "verification": {
            "status": verification_status,
            "business_complete": None,
            "note": "Executor completion is not business completion; use action receipts and required lead review before downstream writes.",
        },
    }
