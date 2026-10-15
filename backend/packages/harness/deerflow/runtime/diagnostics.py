"""Small, process-local numeric diagnostics; never store labels or content."""

from __future__ import annotations

import math
import threading
import time
from datetime import UTC, datetime
from functools import wraps

# ponytail: fixed summaries avoid a metrics dependency and unbounded labels.
# These observations reset on process restart; they are not billing records.
METRIC_NAMES = frozenset({
    "snapshot.save.succeeded", "snapshot.save.failed", "snapshot.save.duration_ms",
    "snapshot.new_content_bytes", "snapshot.new_content_count",
    "orm.json.serialized_bytes", "sqlite.write.duration_ms", "sqlite.write.failed", "sqlite.write.locked",
    "context.input_used", "context.input_limit", "context.pressure", "context.over_limit",
    "context.model_estimate", "context.byte_upper_bound",
    "tool_budget.admitted", "tool_budget.blocked",
    "budget.model.admitted", "budget.model.blocked",
    "budget.web_search.admitted", "budget.web_search.blocked",
    "budget.web_fetch.admitted", "budget.web_fetch.blocked",
    "budget.research.reported_tokens", "budget.research.unknown_usage_calls",
    "budget.research.reserved_tokens", "budget.research.reservation_overruns",
    "sse.retained_per_run", "sse.evicted_events", "sse.subscriber_lag", "sse.replay_cursor_miss",
})
_MAX_VALUE = 1e18
_MAX_COUNT = 2**63 - 1


class RuntimeDiagnostics:
    def __init__(self):
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._started_at = datetime.now(UTC).isoformat()
        self._values = {name: {"count": 0, "sum": 0, "max": 0, "last": None, "saturated": False}
                        for name in sorted(METRIC_NAMES)}

    def record(self, name, value=1):
        """Best effort only: a diagnostic failure must not alter execution."""
        try:
            if name not in METRIC_NAMES or type(value) not in {int, float} or value < 0 or not math.isfinite(value):
                return
            bounded = min(value, _MAX_VALUE)
            with self._lock:
                item = self._values[name]
                count, total = item["count"] + 1, item["sum"] + bounded
                item.update(count=min(count, _MAX_COUNT), sum=min(total, _MAX_VALUE),
                            max=max(item["max"], bounded), last=bounded,
                            saturated=item["saturated"] or value > _MAX_VALUE or count > _MAX_COUNT or total > _MAX_VALUE)
        except Exception:
            return

    def snapshot(self):
        with self._lock:
            values = {name: dict(item) for name, item in self._values.items()}
        return {"scope": "process", "reset_on": "process_restart", "started_at": self._started_at,
                "uptime_seconds": max(0, time.monotonic() - self._started), "metrics": values}


registry = RuntimeDiagnostics()


def record(name, value=1):
    try:
        registry.record(name, value)
    except Exception:
        return


def record_bytes(name, text):
    try:
        record(name, len(text.encode("utf-8")))
    except Exception:
        return


def measured_async(prefix):
    """Time an existing async operation without changing its result or error."""
    def decorate(operation):
        @wraps(operation)
        async def wrapped(*args, **kwargs):
            started = time.perf_counter()
            try:
                result = await operation(*args, **kwargs)
            except BaseException:
                record(f"{prefix}.failed")
                raise
            else:
                record(f"{prefix}.succeeded")
                return result
            finally:
                record(f"{prefix}.duration_ms", (time.perf_counter() - started) * 1000)
        return wrapped
    return decorate
