"""Bounded, content-free process snapshots in a separate private SQLite file."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sqlite3
import stat
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from deerflow.runtime.diagnostics import METRIC_NAMES

logger = logging.getLogger(__name__)

_MAX_PAYLOAD_BYTES = 16 * 1024
_MAX_VALUE = 1e18
_MAX_COUNT = 2**63 - 1
_TABLE = "runtime_diagnostic_samples"
_SNAPSHOT_KEYS = {"scope", "reset_on", "started_at", "uptime_seconds", "metrics"}
_VALUE_KEYS = {"count", "sum", "max", "last", "saturated"}


def _positive_number(value, name):
    if (type(value) not in {int, float} or not 0 < value <= threading.TIMEOUT_MAX
            or not math.isfinite(value)):
        raise ValueError(f"{name} must be a finite positive number")
    return value


def _number(value):
    if type(value) not in {int, float} or not math.isfinite(value) or not 0 <= value <= _MAX_VALUE:
        raise ValueError("Invalid diagnostic number")
    return value


def _utc_time(value):
    if type(value) is not str or len(value) > 64:
        raise ValueError("Invalid diagnostic timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("Invalid diagnostic timestamp")
    return parsed


def _snapshot(value):
    """Copy only the existing registry schema; never persist arbitrary labels."""
    if type(value) is not dict or set(value) != _SNAPSHOT_KEYS:
        raise ValueError("Invalid diagnostic snapshot")
    if value["scope"] != "process" or value["reset_on"] != "process_restart":
        raise ValueError("Invalid diagnostic scope")
    _utc_time(value["started_at"])
    metrics = value["metrics"]
    if type(metrics) is not dict or set(metrics) != METRIC_NAMES:
        raise ValueError("Invalid diagnostic metrics")
    copied = {}
    for name in sorted(METRIC_NAMES):
        item = metrics[name]
        if type(item) is not dict or set(item) != _VALUE_KEYS:
            raise ValueError("Invalid diagnostic sample")
        count, saturated = item["count"], item["saturated"]
        if type(count) is not int or not 0 <= count <= _MAX_COUNT or type(saturated) is not bool:
            raise ValueError("Invalid diagnostic count")
        total, maximum = _number(item["sum"]), _number(item["max"])
        last = None if item["last"] is None else _number(item["last"])
        if (count == 0 and (total != 0 or maximum != 0 or last is not None)) or (count > 0 and last is None):
            raise ValueError("Invalid diagnostic sample")
        if maximum > total or (last is not None and last > maximum):
            raise ValueError("Invalid diagnostic sample")
        copied[name] = {"count": count, "sum": total, "max": maximum, "last": last, "saturated": saturated}
    return {"scope": "process", "reset_on": "process_restart", "started_at": value["started_at"],
            "uptime_seconds": _number(value["uptime_seconds"]), "metrics": copied}


class RuntimeDiagnosticsHistory:
    """One daemon sampler, independent of business ORM and request execution.

    Samples contain process cumulative values, so they must not be summed.
    A forced process exit may lose the last sampling interval. POSIX modes do
    not establish Windows ACLs; the deployment account's inherited ACL applies.
    """

    def __init__(self, directory: Path, source, *, interval_seconds=60, max_samples=10080,
                 max_age_seconds=604800, join_timeout_seconds=2):
        self.directory = Path(directory).absolute()
        self.source = source
        self.interval_seconds = _positive_number(interval_seconds, "interval_seconds")
        if type(max_samples) is not int or not 1 <= max_samples <= 10080:
            raise ValueError("max_samples must be an integer between 1 and 10080")
        self.max_samples = max_samples
        self.max_age_seconds = _positive_number(max_age_seconds, "max_age_seconds")
        if self.max_age_seconds > 604800:
            raise ValueError("max_age_seconds must not exceed 604800")
        self.join_timeout_seconds = _positive_number(join_timeout_seconds, "join_timeout_seconds")
        self._path = self.directory / "runtime.sqlite3"
        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        self._thread = None
        self._closed = False
        self._failure_reported = False

    def start(self):
        """Start at most one writer. Diagnostic startup never blocks business."""
        try:
            with self._state_lock:
                if self._thread is not None or self._closed:
                    return
                self._thread = threading.Thread(target=self._run, name="runtime-diagnostics-history", daemon=True)
                self._thread.start()
        except Exception:
            self._warn_unavailable()

    async def close(self):
        """Request the same writer's final sample, then wait only a finite time."""
        with self._state_lock:
            self._closed = True
            thread = self._thread
        self._stop.set()
        if thread is None or thread.ident is None:
            return
        async def wait_for_writer():
            # A shared executor may be busy with business work, so the deadline
            # must include the whole wait rather than only Thread.join().
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.join_timeout_seconds
            while thread.is_alive():
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.01, remaining))

        joining = asyncio.create_task(wait_for_writer())
        try:
            await asyncio.shield(joining)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(joining)
            except Exception:
                self._warn_unavailable()
            raise
        except Exception:
            self._warn_unavailable()
        if thread.is_alive():
            try:
                logger.warning("Runtime diagnostics history shutdown exceeded its wait window.")
            except Exception:
                pass

    def _run(self):
        try:
            self._capture()
            while not self._stop.wait(self.interval_seconds):
                self._capture()
        finally:
            self._capture()

    def _warn_unavailable(self):
        try:
            with self._state_lock:
                if self._failure_reported:
                    return
                self._failure_reported = True
            logger.warning("Runtime diagnostics history storage unavailable.")
        except Exception:
            pass

    def _verify(self, path, *, directory=False):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Unsafe diagnostic storage")
        expected = stat.S_ISDIR if directory else stat.S_ISREG
        if not expected(info.st_mode):
            raise ValueError("Unsafe diagnostic storage")
        if not directory and info.st_nlink != 1:
            raise ValueError("Unsafe diagnostic storage links")
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise ValueError("Unsafe diagnostic storage owner")

    def _check_paths(self, *, create=False):
        # Inspect ancestors before mkdir/open rather than resolving away links.
        for parent in self.directory.parents:
            if parent.exists() or parent.is_symlink():
                info = parent.lstat()
                if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ValueError("Unsafe diagnostic storage")
        if create:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._verify(self.directory, directory=True)
        if create:
            if os.name != "nt":
                self.directory.chmod(0o700)
            if self._path.exists() or self._path.is_symlink():
                self._verify(self._path)
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self._path, flags, 0o600)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or (hasattr(os, "getuid") and info.st_uid != os.getuid())):
                    raise ValueError("Unsafe diagnostic storage")
                if os.name != "nt":
                    os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        self._verify(self._path)
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self._path) + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                self._verify(sidecar)

    def _capture(self):
        try:
            snapshot = _snapshot(self.source.snapshot())
            payload = json.dumps(snapshot, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            if len(payload.encode("utf-8")) > _MAX_PAYLOAD_BYTES:
                raise ValueError("Diagnostic payload exceeds its size limit")
            captured = datetime.now(UTC)
            self._check_paths(create=True)
            # ponytail: one low-frequency SQLite transaction avoids rewriting
            # all history. This private connection has no business ORM hooks.
            with closing(sqlite3.connect(self._path, timeout=0.25)) as connection:
                connection.execute("PRAGMA journal_mode=DELETE")
                with connection:
                    connection.execute(f"CREATE TABLE IF NOT EXISTS {_TABLE} ("
                                       "id INTEGER PRIMARY KEY AUTOINCREMENT, captured_at TEXT NOT NULL, "
                                       "captured_epoch REAL NOT NULL, payload TEXT NOT NULL)")
                    connection.execute(f"INSERT INTO {_TABLE} (captured_at, captured_epoch, payload) VALUES (?, ?, ?)",
                                       (captured.isoformat(), captured.timestamp(), payload))
                    connection.execute(f"DELETE FROM {_TABLE} WHERE captured_epoch < ?",
                                       (captured.timestamp() - self.max_age_seconds,))
                    connection.execute(f"DELETE FROM {_TABLE} WHERE id <= "
                                       f"(SELECT id FROM {_TABLE} ORDER BY id DESC LIMIT 1 OFFSET ?)",
                                       (self.max_samples,))
            with self._state_lock:
                self._failure_reported = False
        except Exception:
            self._warn_unavailable()

    def read(self, limit=20, before_id=None):
        """Latest-first keyset history; damaged rows never leave this module."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer between 1 and 100")
        if before_id is not None and (type(before_id) is not int or not 1 <= before_id <= _MAX_COUNT):
            raise ValueError("before_id must be a positive SQLite integer")
        result = {"scope": "history", "storage": "unavailable", "sample_interval_seconds": self.interval_seconds,
                  "max_samples": self.max_samples, "max_age_seconds": self.max_age_seconds,
                  "items": [], "next_before_id": None}
        try:
            self._check_paths()
            with closing(sqlite3.connect(self._path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as connection:
                cutoff = datetime.now(UTC).timestamp() - self.max_age_seconds
                floor_row = connection.execute(f"SELECT id FROM {_TABLE} WHERE captured_epoch >= ? "
                                               "ORDER BY id DESC LIMIT 1 OFFSET ?",
                                               (cutoff, self.max_samples - 1)).fetchone()
                floor = floor_row[0] if floor_row else 1
                cursor_id = before_id
                items = []
                scanned = 0
                while len(items) <= limit and scanned < self.max_samples:
                    bounds = " AND id < ?" if cursor_id is not None else ""
                    parameters = [_MAX_PAYLOAD_BYTES, cutoff, floor]
                    if cursor_id is not None:
                        parameters.append(cursor_id)
                    parameters.append(min(100, self.max_samples - scanned))
                    rows = connection.execute(
                        f"SELECT id, CASE WHEN typeof(captured_at) = 'text' AND "
                        "length(CAST(captured_at AS BLOB)) <= 64 THEN captured_at END, "
                        "CASE WHEN typeof(captured_epoch) IN ('integer', 'real') THEN captured_epoch END, "
                        "CASE WHEN typeof(payload) = 'text' AND length(CAST(payload AS BLOB)) <= ? THEN payload END "
                        f"FROM {_TABLE} WHERE captured_epoch >= ? AND id >= ?{bounds} ORDER BY id DESC LIMIT ?",
                        parameters,
                    ).fetchall()
                    if not rows:
                        break
                    for row_id, captured_at, captured_epoch, payload in rows:
                        scanned += 1
                        cursor_id = row_id
                        try:
                            if type(row_id) is not int or row_id <= 0 or type(payload) is not str:
                                continue
                            if type(captured_epoch) not in {int, float} or not math.isfinite(captured_epoch):
                                continue
                            if abs(_utc_time(captured_at).timestamp() - captured_epoch) > 0.001:
                                continue
                            snapshot = _snapshot(json.loads(payload))
                            items.append({"id": row_id, "captured_at": captured_at, "snapshot": snapshot})
                        except (TypeError, ValueError, OverflowError, RecursionError):
                            continue
                        if len(items) > limit:
                            break
                result["storage"] = "available"
                result["items"] = items[:limit]
                if len(items) > limit:
                    result["next_before_id"] = items[limit - 1]["id"]
        except Exception:
            self._warn_unavailable()
        return result
