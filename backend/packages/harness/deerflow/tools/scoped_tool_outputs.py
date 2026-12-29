"""Read-only paging of tool outputs registered in one server-owned execution scope."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any

from langchain.tools import ToolRuntime, tool

from deerflow.filesystem import io_path

READ_TOOL_OUTPUT = "read_tool_output"
MAX_OUTPUT_PAGE_CHARS = 4_000
_OUTPUT_ID = re.compile(r"[a-f0-9]{32}")


async def run_output_io(function, *args, **kwargs):
    """Do not release a cancelled worker while its output file thread is active."""
    pending = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        # Retrieve any file failure during cleanup without replacing cancellation.
        if not pending.cancelled():
            pending.exception()
        raise


class ScopedToolOutputs:
    """An immutable output registry outside sandbox mounts and artifact downloads.

    ``scope`` and ``storage_root`` come from the authenticated server, never tool
    arguments. The same scope can reopen outputs after an approval checkpoint.
    """

    def __init__(self, *, scope: dict[str, Any], storage_root: Path):
        if not scope or not scope.get("user_id") or not scope.get("thread_id"):
            raise ValueError("Tool output paging requires an authenticated execution scope")
        self.scope = dict(scope)
        scope_hash = hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        self.scope_hash = scope_hash
        self.directory = io_path(storage_root.absolute() / scope_hash)

    def check_scope(self, runtime: Any) -> None:
        context = getattr(runtime, "context", None)
        if not isinstance(context, dict) or any(context.get(key) != value for key, value in self.scope.items()):
            raise PermissionError("Tool output belongs to a different execution scope")

    def _path(self, output_id: str, suffix: str) -> Path:
        if not _OUTPUT_ID.fullmatch(output_id):
            raise ValueError("Invalid tool output id")
        path = self.directory / (output_id + suffix)
        # Reject a substituted directory/file symlink, including a sibling or
        # parent scope; the model never supplies a filesystem path.
        if path.resolve() != path.absolute():
            raise PermissionError("Tool output storage path has changed")
        return path

    def save(self, content: str, *, tool_name: str, outcome: str, runtime: Any) -> dict[str, Any]:
        self.check_scope(runtime)
        output_id = uuid.uuid4().hex
        content_path = self._path(output_id, ".txt")
        metadata_path = self._path(output_id, ".json")
        self.directory.mkdir(parents=True, exist_ok=True)
        metadata = {
            "output_id": output_id,
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "total_chars": len(content),
            "source_tool": tool_name,
            "source_outcome": outcome,
        }
        # Unique ids + exclusive creation prevent a later result from replacing
        # the original. Publish metadata last so incomplete writes are unreadable.
        with content_path.open("x", encoding="utf-8", newline="") as file:
            file.write(content)
        with metadata_path.open("x", encoding="utf-8") as file:
            json.dump(metadata, file, ensure_ascii=False)
        return metadata

    def register_preview(self, output_id: str, preview_hash: str) -> None:
        """Retain the exact server-generated preview across checkpoint recovery."""
        with self._path(output_id, ".preview").open("x", encoding="ascii") as file:
            file.write(preview_hash)

    def has_preview(self, output_id: str, preview_hash: str) -> bool:
        try:
            with self._path(output_id, ".preview").open(encoding="ascii") as file:
                return file.read(65) == preview_hash
        except (OSError, ValueError):
            return False

    def read(self, output_id: str, sha256: str, offset: int, limit: int, *, runtime: Any) -> dict[str, Any]:
        self.check_scope(runtime)
        if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= MAX_OUTPUT_PAGE_CHARS:
            raise ValueError("Use a nonnegative character offset and a page limit from 1 to 4000")
        metadata_path = self._path(output_id, ".json")
        content_path = self._path(output_id, ".txt")
        with metadata_path.open(encoding="utf-8") as file:
            metadata = json.loads(file.read(4096))
        if metadata["output_id"] != output_id or metadata["sha256"] != sha256:
            raise ValueError("Tool output hash does not match the original reference")
        if offset > metadata["total_chars"]:
            raise ValueError("Tool output offset exceeds the original length")
        digest = hashlib.sha256()
        total = 0
        pieces = []
        # Bound memory even for a very large result, while verifying that every
        # page still comes from the exact registered original.
        with content_path.open(encoding="utf-8", newline="") as file:
            while chunk := file.read(65_536):
                digest.update(chunk.encode("utf-8"))
                start, end = max(0, offset - total), min(len(chunk), offset + limit - total)
                if start < end:
                    pieces.append(chunk[start:end])
                total += len(chunk)
        if digest.hexdigest() != sha256 or total != metadata["total_chars"]:
            raise ValueError("Tool output original has changed")
        content = "".join(pieces)
        next_offset = offset + len(content)
        return {"status": "ok", **metadata, "offset": offset, "content": content,
                "next_offset": next_offset if next_offset < total else None}

    def reader_tool(self):
        @tool(READ_TOOL_OUTPUT)
        async def read_tool_output(output_id: str, sha256: str, offset: int = 0, limit: int = MAX_OUTPUT_PAGE_CHARS,
                                   *, runtime: ToolRuntime) -> str:
            """Read a page of an MCP output from this execution's original output_id and sha256 reference.

            Offsets and limits count Unicode characters. Each page is at most
            4000 characters; continue at next_offset until it is null. Reading
            an output does not change its source tool's success or failure.
            """
            try:
                result = await run_output_io(self.read, output_id, sha256, offset, limit, runtime=runtime)
            except (OSError, ValueError, KeyError, TypeError, PermissionError):
                result = {"status": "error", "error": "Output unavailable, changed, or outside this execution scope"}
            return json.dumps(result, ensure_ascii=False)

        return read_tool_output
