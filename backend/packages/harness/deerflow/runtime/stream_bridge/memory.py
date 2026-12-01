"""In-memory stream bridge backed by an in-process event log."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from deerflow.runtime.diagnostics import record

from .base import END_SENTINEL, HEARTBEAT_SENTINEL, StreamBridge, StreamEvent

logger = logging.getLogger(__name__)


@dataclass
class _RunStream:
    events: list[StreamEvent] = field(default_factory=list)
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    ended: bool = False
    start_offset: int = 0
    execution: dict | None = None


class MemoryStreamBridge(StreamBridge):
    """Per-run in-memory event log implementation.

    Events are retained for a bounded time window per run so late subscribers
    and reconnecting clients can replay buffered events from ``Last-Event-ID``.
    """

    def __init__(self, *, queue_maxsize: int = 256) -> None:
        if type(queue_maxsize) is not int or queue_maxsize <= 0:
            raise ValueError("queue_maxsize must be a positive integer")
        self._maxsize = queue_maxsize
        self._streams: dict[str, _RunStream] = {}
        self._counters: dict[str, int] = {}
        self._retained_events = 0

    def diagnostics(self) -> dict:
        """Current retained event log totals, not an SSE consumer queue."""
        return {"available": True, "kind": "retained_event_log", "streams": len(self._streams),
                "retained_events": self._retained_events, "per_run_limit": self._maxsize}

    # -- helpers ---------------------------------------------------------------

    def _get_or_create_stream(self, run_id: str) -> _RunStream:
        if run_id not in self._streams:
            self._streams[run_id] = _RunStream()
            self._counters[run_id] = 0
        return self._streams[run_id]

    def _next_id(self, run_id: str) -> str:
        self._counters[run_id] = self._counters.get(run_id, 0) + 1
        ts = int(time.time() * 1000)
        seq = self._counters[run_id] - 1
        return f"{ts}-{seq}"

    def _resolve_start_offset(self, stream: _RunStream, last_event_id: str | None) -> int:
        if last_event_id is None:
            return stream.start_offset

        for index, entry in enumerate(stream.events):
            if entry.id == last_event_id:
                return stream.start_offset + index + 1

        if stream.events:
            record("sse.replay_cursor_miss")
            logger.warning(
                "last_event_id=%s not found in retained buffer; replaying from earliest retained event",
                last_event_id,
            )
        return stream.start_offset

    # -- StreamBridge API ------------------------------------------------------

    async def begin_segment(self, run_id: str) -> str | None:
        stream = self._get_or_create_stream(run_id)
        async with stream.condition:
            cursor = stream.events[-1].id if stream.events else None
            stream.ended = False
            stream.condition.notify_all()
            return cursor

    async def publish(self, run_id: str, event: str, data: Any) -> None:
        stream = self._get_or_create_stream(run_id)
        async with stream.condition:
            if event == "custom" and isinstance(data, dict) and data.get("type") == "execution_trace" and data.get("version") == 1:
                from deerflow.runtime.serialization import serialize_lc_object

                data = serialize_lc_object(data)
                previous = {} if data.get("reset") or stream.execution is None else {item["id"]: item for item in stream.execution["entries"]}
                previous.update({item["id"]: item for item in data["entries"]})
                stream.execution = {**data, "reset": True, "entries": list(previous.values())}
            stream.events.append(StreamEvent(id=self._next_id(run_id), event=event, data=data))
            current = self._streams.get(run_id) is stream
            if current:
                self._retained_events += 1
            if len(stream.events) > self._maxsize:
                overflow = len(stream.events) - self._maxsize
                del stream.events[:overflow]
                stream.start_offset += overflow
                if current:
                    self._retained_events -= overflow
                record("sse.evicted_events", overflow)
            record("sse.retained_per_run", len(stream.events))
            stream.condition.notify_all()

    async def publish_end(self, run_id: str) -> None:
        stream = self._get_or_create_stream(run_id)
        async with stream.condition:
            stream.ended = True
            stream.condition.notify_all()

    async def subscribe(
        self,
        run_id: str,
        *,
        last_event_id: str | None = None,
        heartbeat_interval: float = 15.0,
        execution_snapshot: bool = False,
    ) -> AsyncIterator[StreamEvent]:
        stream = self._get_or_create_stream(run_id)
        async with stream.condition:
            next_offset = self._resolve_start_offset(stream, last_event_id)
            snapshot = None
            if execution_snapshot and stream.execution is not None:
                snapshot = StreamEvent(id=stream.events[-1].id if stream.events else "", event="custom", data=stream.execution)
        if snapshot is not None:
            yield snapshot
            snapshot = None

        while True:
            async with stream.condition:
                if next_offset < stream.start_offset:
                    record("sse.subscriber_lag")
                    logger.warning(
                        "subscriber for run %s fell behind retained buffer; resuming from offset %s",
                        run_id,
                        stream.start_offset,
                    )
                    if execution_snapshot and stream.execution is not None:
                        entry = StreamEvent(id=stream.events[-1].id, event="custom", data=stream.execution)
                        next_offset = stream.start_offset
                        # Yield outside the condition; never hold its lock across a consumer await.
                        snapshot = entry
                    else:
                        next_offset = stream.start_offset

                local_index = next_offset - stream.start_offset
                if snapshot is not None:
                    entry, snapshot = snapshot, None
                elif 0 <= local_index < len(stream.events):
                    entry = stream.events[local_index]
                    next_offset += 1
                elif stream.ended:
                    entry = END_SENTINEL
                else:
                    try:
                        await asyncio.wait_for(stream.condition.wait(), timeout=heartbeat_interval)
                    except TimeoutError:
                        entry = HEARTBEAT_SENTINEL
                    else:
                        continue

            if entry is END_SENTINEL:
                yield END_SENTINEL
                return
            yield entry

    def subscribe_execution(self, run_id: str, *, last_event_id: str | None = None):
        return self.subscribe(run_id, last_event_id=last_event_id, execution_snapshot=True)

    async def cleanup(self, run_id: str, *, delay: float = 0) -> None:
        target = self._streams.get(run_id)
        last_id = target.events[-1].id if target and target.events else None
        if delay > 0:
            await asyncio.sleep(delay)
        if target is not self._streams.get(run_id) or (target is not None and (
            not target.ended or (target.events[-1].id if target.events else None) != last_id)):
            return
        self._streams.pop(run_id, None)
        self._counters.pop(run_id, None)
        if target is not None:
            self._retained_events -= len(target.events)

    async def close(self) -> None:
        self._streams.clear()
        self._counters.clear()
        self._retained_events = 0
