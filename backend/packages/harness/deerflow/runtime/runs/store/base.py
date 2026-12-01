"""Abstract interface for run metadata storage.

RunManager depends on this interface. Implementations:
- MemoryRunStore: in-memory dict (development, tests)
- Future: RunRepository backed by SQLAlchemy ORM

All methods accept an optional user_id for user isolation.
When user_id is None, no user filtering is applied (single-user mode).
"""

from __future__ import annotations

import abc
from typing import Any

TOKEN_USAGE_BY_MODEL_KEY = "token_usage_by_model"
TERMINAL_TOKEN_USAGE_STATUSES = ("success", "error", "timeout", "interrupted")
_TOKEN_FIELDS = ("input_tokens", "output_tokens", "total_tokens")


def validated_model_usage(by_model, totals):
    """Only complete model buckets matching all persisted counters are usable."""
    if not isinstance(by_model, dict):
        return None
    result = {}
    for model, usage in by_model.items():
        if not isinstance(model, str) or not model.strip() or not isinstance(usage, dict):
            return None
        if any(type(usage.get(key)) is not int or usage[key] < 0 for key in _TOKEN_FIELDS):
            return None
        result[model] = {key: usage[key] for key in _TOKEN_FIELDS}
    if any(sum(bucket[key] for bucket in result.values()) != totals.get(key, 0) for key in _TOKEN_FIELDS):
        return None
    return result


def usage_metadata(metadata, by_model, totals):
    """Merge server counters without overwriting other run metadata."""
    updated = dict(metadata or {})
    previous = updated.pop(TOKEN_USAGE_BY_MODEL_KEY, None)
    buckets = validated_model_usage(by_model if by_model is not None else previous, totals)
    if by_model is not None and buckets is None:
        raise ValueError("Model token usage must match run token totals")
    if buckets is not None:
        updated[TOKEN_USAGE_BY_MODEL_KEY] = buckets
    return updated


def merge_run_metadata(metadata, updates):
    """Apply server-owned metadata updates, removing keys with a null value."""
    merged = dict(metadata or {})
    for key, value in updates.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def aggregate_token_usage(runs, aggregate=None):
    """Accumulate one bounded batch with shared model attribution and fallback."""
    if aggregate is None:
        aggregate = {"total_tokens": 0, "total_input_tokens": 0, "total_output_tokens": 0, "total_runs": 0,
                     "by_model": {}, "by_caller": {"lead_agent": 0, "subagent": 0, "middleware": 0}}
    by_model = aggregate["by_model"]
    for run in runs:
        aggregate["total_runs"] += 1
        for key in ("total_tokens", "total_input_tokens", "total_output_tokens"):
            aggregate[key] += run.get(key, 0) or 0
        for key, field in (("lead_agent", "lead_agent_tokens"), ("subagent", "subagent_tokens"), ("middleware", "middleware_tokens")):
            aggregate["by_caller"][key] += run.get(field, 0) or 0
        totals = {key: run.get("total_" + key if key != "total_tokens" else key, 0) or 0 for key in _TOKEN_FIELDS}
        buckets = validated_model_usage((run.get("metadata") or {}).get(TOKEN_USAGE_BY_MODEL_KEY), totals)
        model_tokens = {model: bucket["total_tokens"] for model, bucket in buckets.items()} if buckets is not None else {run.get("model_name") or "unknown": totals["total_tokens"]}
        for model, tokens in model_tokens.items():
            entry = by_model.setdefault(model, {"tokens": 0, "runs": 0})
            entry["tokens"] += tokens
            entry["runs"] += 1
    return aggregate


class RunStore(abc.ABC):
    @abc.abstractmethod
    async def put(
        self,
        run_id: str,
        *,
        thread_id: str,
        assistant_id: str | None = None,
        user_id: str | None = None,
        model_name: str | None = None,
        status: str = "pending",
        multitask_strategy: str = "reject",
        metadata: dict[str, Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        error: str | None = None,
        created_at: str | None = None,
    ) -> None:
        pass

    @abc.abstractmethod
    async def get(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
    ) -> dict[str, Any] | None:
        pass

    @abc.abstractmethod
    async def list_by_thread(
        self,
        thread_id: str,
        *,
        user_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        pass

    @abc.abstractmethod
    async def update_status(
        self,
        run_id: str,
        status: str,
        *,
        error: str | None = None,
        metadata_updates: dict[str, Any] | None = None,
    ) -> bool | None:
        """Update lifecycle and supplied server metadata keys together.

        Returns ``False`` when the store can prove no row was updated. Older or
        lightweight stores may return ``None`` when they cannot report rowcount.
        """
        pass

    @abc.abstractmethod
    async def delete(self, run_id: str) -> None:
        pass

    @abc.abstractmethod
    async def update_model_name(
        self,
        run_id: str,
        model_name: str | None,
    ) -> None:
        """Update the model_name field for an existing run."""
        pass

    @abc.abstractmethod
    async def update_run_completion(
        self,
        run_id: str,
        *,
        status: str,
        total_input_tokens: int = 0,
        total_output_tokens: int = 0,
        total_tokens: int = 0,
        llm_call_count: int = 0,
        lead_agent_tokens: int = 0,
        subagent_tokens: int = 0,
        middleware_tokens: int = 0,
        token_usage_by_model: dict | None = None,
        ndt_business_outcome: dict | None = None,
        message_count: int = 0,
        last_ai_message: str | None = None,
        first_human_message: str | None = None,
        error: str | None = None,
    ) -> bool | None:
        """Persist final completion fields.

        Returns ``False`` when the store can prove no row was updated.
        """
        pass

    async def update_run_progress(
        self,
        run_id: str,
        *,
        total_input_tokens: int | None = None,
        total_output_tokens: int | None = None,
        total_tokens: int | None = None,
        llm_call_count: int | None = None,
        lead_agent_tokens: int | None = None,
        subagent_tokens: int | None = None,
        middleware_tokens: int | None = None,
        token_usage_by_model: dict | None = None,
        message_count: int | None = None,
        last_ai_message: str | None = None,
        first_human_message: str | None = None,
    ) -> None:
        """Persist a best-effort running snapshot without changing run status."""
        return None

    @abc.abstractmethod
    async def list_pending(self, *, before: str | None = None) -> list[dict[str, Any]]:
        pass

    @abc.abstractmethod
    async def list_inflight(self, *, before: str | None = None) -> list[dict[str, Any]]:
        """Return persisted runs that are still ``pending`` or ``running``."""
        pass

    @abc.abstractmethod
    async def aggregate_tokens_by_thread(self, thread_id: str, *, include_active: bool = False) -> dict[str, Any]:
        """Aggregate token usage for completed runs in a thread.

        Returns a dict with keys: total_tokens, total_input_tokens,
        total_output_tokens, total_runs, by_model (model_name → {tokens, runs}),
        by_caller ({lead_agent, subagent, middleware}).
        """
        pass
