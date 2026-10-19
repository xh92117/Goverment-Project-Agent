"""Request-local delegation deduplication and server-owned execution receipts."""

import asyncio
import copy
import threading
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import contextmanager, nullcontext
from typing import Any

from app.ndt.json_utils import canonical_json_hash
from deerflow.tools.builtins.task_tool import _summarize_usage

_OUTPUT_REFERENCE_KEYS = {
    "analysis_id",
    "attempt_id",
    "content_hash",
    "dataset_id",
    "dataset_version",
    "deliverable_id",
    "deliverable_kind",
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
                     "message": "工具名称不在当前目录中；尚未执行资料读取，不能据此判断文件权限。项目资料操作须选择 ndt_action，再由子智能体调用具体 operation。"}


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
    return canonical_json_hash(payload)


class DelegationRegistry:
    """Join or reuse identical new assignments within one orchestrator run."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._tasks: dict[str, asyncio.Task[dict[str, Any]]] = {}

    async def run(self, fingerprint: str, factory: Callable[[], Awaitable[dict[str, Any]]], *,
                  state: DelegationState | None = None, state_revision: int = 0) -> dict[str, Any]:
        async with self._lock:
            with state.cache_guard(state_revision) if state is not None else nullcontext(True) as cacheable:
                task = self._tasks.get(fingerprint) if cacheable else None
                created = task is None
                if task is None:
                    task = asyncio.create_task(factory())
                    if cacheable:
                        self._tasks[fingerprint] = task

        try:
            result = await task if created else await asyncio.shield(task)
        except BaseException:
            if created:
                await self._discard(fingerprint, task)
            raise

        if created and result.get("execution_status") != "completed":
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
) -> dict[str, Any]:
    calls = [
        call
        for message in ai_messages
        for call in message.get("tool_calls", [])
        if isinstance(call, dict) and isinstance(call.get("name"), str)
    ]
    tool_names = Counter(call["name"] for call in calls)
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
        "tool_calls": {"total": sum(tool_names.values()), "by_name": dict(sorted(tool_names.items()))},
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
