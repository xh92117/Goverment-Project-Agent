"""In-memory RunStore. Used when database.backend=memory (default) and in tests.

Equivalent to the original RunManager._runs dict behavior.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from deerflow.runtime.runs.schemas import NDT_BUSINESS_OUTCOME_KEY
from deerflow.runtime.runs.store.base import TERMINAL_TOKEN_USAGE_STATUSES, TOKEN_USAGE_BY_MODEL_KEY, RunStore, aggregate_token_usage, merge_run_metadata, usage_metadata


class MemoryRunStore(RunStore):
    def __init__(self) -> None:
        self._runs: dict[str, dict[str, Any]] = {}

    async def put(
        self,
        run_id,
        *,
        thread_id,
        assistant_id=None,
        user_id=None,
        model_name=None,
        status="pending",
        multitask_strategy="reject",
        metadata=None,
        kwargs=None,
        error=None,
        created_at=None,
    ):
        now = datetime.now(UTC).isoformat()
        metadata = dict(metadata or {})
        metadata.pop(TOKEN_USAGE_BY_MODEL_KEY, None)
        previous = self._runs.get(run_id, {})
        if TOKEN_USAGE_BY_MODEL_KEY in previous.get("metadata", {}):
            metadata[TOKEN_USAGE_BY_MODEL_KEY] = previous["metadata"][TOKEN_USAGE_BY_MODEL_KEY]
        self._runs[run_id] = {
            "run_id": run_id,
            "thread_id": thread_id,
            "assistant_id": assistant_id,
            "user_id": user_id,
            "model_name": model_name,
            "status": status,
            "multitask_strategy": multitask_strategy,
            "metadata": metadata or {},
            "kwargs": kwargs or {},
            "error": error,
            "created_at": created_at or now,
            "updated_at": now,
        }

    async def get(self, run_id, *, user_id=None):
        run = self._runs.get(run_id)
        if run is None:
            return None
        if user_id is not None and run.get("user_id") != user_id:
            return None
        return run

    async def list_by_thread(self, thread_id, *, user_id=None, limit=100):
        # Windows clocks may assign the same timestamp to consecutive inserts.
        # Stable sorting then preserves newest insertion first for ties.
        results = [r for r in reversed(self._runs.values()) if r["thread_id"] == thread_id and (user_id is None or r.get("user_id") == user_id)]
        results.sort(key=lambda r: r["created_at"], reverse=True)
        return results[:limit]

    async def update_status(self, run_id, status, *, error=None, metadata_updates=None):
        run = self._runs.get(run_id)
        if run is None:
            return False
        run["status"] = status
        if error is not None:
            run["error"] = error
        if metadata_updates:
            run["metadata"] = merge_run_metadata(run.get("metadata"), metadata_updates)
        run["updated_at"] = datetime.now(UTC).isoformat()
        return True

    async def update_model_name(self, run_id, model_name):
        if run_id in self._runs:
            self._runs[run_id]["model_name"] = model_name
            self._runs[run_id]["updated_at"] = datetime.now(UTC).isoformat()

    async def delete(self, run_id):
        self._runs.pop(run_id, None)

    async def update_run_completion(self, run_id, *, status, **kwargs):
        if run_id in self._runs:
            run = self._runs[run_id]
            by_model = kwargs.pop(TOKEN_USAGE_BY_MODEL_KEY, None)
            outcome = kwargs.pop(NDT_BUSINESS_OUTCOME_KEY, None)
            totals = {key: (kwargs[field] if kwargs.get(field) is not None else run.get(field, 0)) or 0 for key, field in
                      (("input_tokens", "total_input_tokens"), ("output_tokens", "total_output_tokens"), ("total_tokens", "total_tokens"))}
            metadata = usage_metadata(run.get("metadata"), by_model, totals)
            if outcome is not None:
                metadata[NDT_BUSINESS_OUTCOME_KEY] = outcome
            self._runs[run_id]["status"] = status
            for key, value in kwargs.items():
                if value is not None:
                    self._runs[run_id][key] = value
            run["metadata"] = metadata
            self._runs[run_id]["updated_at"] = datetime.now(UTC).isoformat()
            return True
        return False

    async def update_run_progress(self, run_id, **kwargs):
        if run_id in self._runs and self._runs[run_id].get("status") == "running":
            run = self._runs[run_id]
            by_model = kwargs.pop(TOKEN_USAGE_BY_MODEL_KEY, None)
            totals = {key: (kwargs[field] if kwargs.get(field) is not None else run.get(field, 0)) or 0 for key, field in
                      (("input_tokens", "total_input_tokens"), ("output_tokens", "total_output_tokens"), ("total_tokens", "total_tokens"))}
            metadata = usage_metadata(run.get("metadata"), by_model, totals)
            for key, value in kwargs.items():
                if value is not None:
                    self._runs[run_id][key] = value
            run["metadata"] = metadata
            self._runs[run_id]["updated_at"] = datetime.now(UTC).isoformat()

    async def list_pending(self, *, before=None):
        now = before or datetime.now(UTC).isoformat()
        results = [r for r in self._runs.values() if r["status"] == "pending" and r["created_at"] <= now]
        results.sort(key=lambda r: r["created_at"])
        return results

    async def list_inflight(self, *, before=None):
        now = before or datetime.now(UTC).isoformat()
        results = [r for r in self._runs.values() if r["status"] in ("pending", "running") and r["created_at"] <= now]
        results.sort(key=lambda r: r["created_at"])
        return results

    async def aggregate_tokens_by_thread(self, thread_id: str, *, include_active: bool = False) -> dict[str, Any]:
        statuses = TERMINAL_TOKEN_USAGE_STATUSES + (("running", "waiting_approval") if include_active else ())
        completed = [r for r in self._runs.values() if r["thread_id"] == thread_id and r.get("status") in statuses]
        return aggregate_token_usage(completed)
