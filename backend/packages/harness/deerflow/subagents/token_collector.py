"""Callback handler that collects LLM token usage within a subagent.

Each subagent execution creates its own collector. After the subagent
finishes, the collected records are transferred to the parent RunJournal
via :meth:`RunJournal.record_external_llm_usage_records`.
"""

from __future__ import annotations

import threading
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler


class SubagentTokenCollector(BaseCallbackHandler):
    """Lightweight callback handler that collects LLM token usage within a subagent."""

    def __init__(self, caller: str, model_name: str | None = None):
        super().__init__()
        self.caller = caller
        self.model_name = model_name or "unknown"
        self._model_names: dict[str, str] = {}
        self._lock = threading.Lock()
        self._records: list[dict[str, int | str]] = []
        self._counted_run_ids: set[str] = set()
        self._attempted_run_ids: set[str] = set()
        self._responded_run_ids: set[str] = set()
        self._failed_run_ids: set[str] = set()

    def on_chat_model_start(self, serialized: dict, messages: list, *, run_id: Any, **kwargs: Any) -> None:
        with self._lock:
            self._attempted_run_ids.add(str(run_id))
            metadata = kwargs.get("metadata") or {}
            self._model_names[str(run_id)] = metadata.get("deerflow_model_name") or self.model_name

    def on_llm_start(self, serialized: dict, prompts: list[str], *, run_id: Any, **kwargs: Any) -> None:
        with self._lock:
            self._attempted_run_ids.add(str(run_id))
            metadata = kwargs.get("metadata") or {}
            self._model_names[str(run_id)] = metadata.get("deerflow_model_name") or self.model_name

    def on_llm_error(self, error: BaseException, *, run_id: Any, **kwargs: Any) -> None:
        with self._lock:
            rid = str(run_id)
            self._attempted_run_ids.add(rid)
            self._failed_run_ids.add(rid)
            self._model_names.pop(rid, None)

    def on_llm_end(
        self,
        response: Any,
        *,
        run_id: Any,
        tags: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        rid = str(run_id)
        with self._lock:
            self._attempted_run_ids.add(rid)
            self._responded_run_ids.add(rid)
            if rid in self._counted_run_ids:
                return
            for generation in response.generations:
                for gen in generation:
                    if not hasattr(gen, "message"):
                        continue
                    usage = getattr(gen.message, "usage_metadata", None)
                    usage_dict = dict(usage) if usage else {}
                    input_tk = usage_dict.get("input_tokens", 0) or 0
                    output_tk = usage_dict.get("output_tokens", 0) or 0
                    total_tk = usage_dict.get("total_tokens", 0) or 0
                    if total_tk <= 0:
                        total_tk = input_tk + output_tk
                    if total_tk <= 0:
                        continue
                    self._counted_run_ids.add(rid)
                    self._records.append(
                        {
                            "source_run_id": rid,
                            "caller": self.caller,
                            "model_name": self._model_names.pop(rid, self.model_name),
                            "input_tokens": input_tk,
                            "output_tokens": output_tk,
                            "total_tokens": total_tk,
                        }
                    )
                    response_metadata = getattr(gen.message, "response_metadata", None)
                    if isinstance(response_metadata, dict):
                        actual_model = response_metadata.get("model_name") or response_metadata.get("model")
                        if isinstance(actual_model, str) and actual_model:
                            self._records[-1]["actual_model_name"] = actual_model
                    return

    def snapshot_records(self) -> list[dict[str, int | str]]:
        """Return a copy of the accumulated usage records."""
        with self._lock:
            return list(self._records)

    def snapshot_call_stats(self) -> dict[str, int]:
        """Per-execution callback counts; unreported attempts are not free calls."""
        with self._lock:
            return {
                "model_attempts": len(self._attempted_run_ids),
                "model_responses": len(self._responded_run_ids),
                "model_errors": len(self._failed_run_ids),
                "unknown_usage_calls": len(self._attempted_run_ids - self._counted_run_ids),
            }
