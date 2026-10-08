"""Bounded text-file tools for a temporary worker's own conversation."""

import os
import stat
from types import SimpleNamespace

from langchain.tools import tool

from deerflow.config.paths import get_paths
from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.sandbox.file_operation_lock import get_file_operation_lock
from deerflow.sandbox.file_versions import FileVersionConflict, check_approved_file_version, file_version_error, local_file_version
from deerflow.tools.types import Runtime
from deerflow.uploads.manager import normalize_filename, open_upload_file_no_symlink

MAX_READ_BYTES = 1024 * 1024
MAX_WRITE_BYTES = 100 * 1024


def _scope(runtime: Runtime) -> tuple[str, str]:
    context = runtime.context or {}
    thread_id = context.get("thread_id")
    task_id = context.get("ndt_task_id")
    if not isinstance(thread_id, str) or not isinstance(task_id, str) or len(task_id) != 32 or any(c not in "0123456789abcdef" for c in task_id):
        raise PermissionError("Conversation file tools require a temporary worker scope")
    owner = resolve_runtime_user_id(runtime)
    if context.get("user_id") != owner:
        raise PermissionError("Conversation file owner mismatch")
    return owner, thread_id


def _filename(name: str) -> str:
    if not isinstance(name, str) or normalize_filename(name) != name or any(ord(char) < 32 or char in '<>:"|?*' for char in name) or name.endswith((" ", ".")):
        raise ValueError("Use a filename from this conversation, without a path")
    return name


def _read_text(owner: str, thread_id: str, filename: str, *, offset: int = 0, limit: int = 20000) -> dict:
    name = _filename(filename)
    if offset < 0 or not 1 <= limit <= 20000:
        raise ValueError("Invalid text range")
    path = get_paths().sandbox_uploads_dir(thread_id, user_id=owner) / name
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise PermissionError("Only regular uploaded files can be read")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise PermissionError("Uploaded file changed during read")
        if opened.st_size > MAX_READ_BYTES:
            raise ValueError("Text file is too large for the bounded reader")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            value = stream.read(MAX_READ_BYTES + 1).decode("utf-8-sig")
    finally:
        if fd >= 0:
            os.close(fd)
    return {"filename": name, "text": value[offset:offset + limit], "next_offset": offset + limit if offset + limit < len(value) else None}


def _write_text(owner: str, thread_id: str, task_id: str, filename: str, content: str) -> str:
    name = _filename(filename)
    if not isinstance(content, str) or len(content.encode("utf-8")) > MAX_WRITE_BYTES:
        raise ValueError("Output text exceeds the per-file limit")
    paths = get_paths()
    outputs = paths.sandbox_outputs_dir(thread_id, user_id=owner)
    outputs.mkdir(parents=True, exist_ok=True)
    if outputs.is_symlink() or not outputs.resolve().is_relative_to(paths.thread_dir(thread_id, user_id=owner).resolve()):
        raise PermissionError("Unsafe conversation output directory")
    path = outputs / f"{task_id}-{name}"
    resource = SimpleNamespace(id="conversation", file_version=local_file_version)
    with get_file_operation_lock(resource, str(path)):
        check_approved_file_version(resource, str(path))
        path, stream = open_upload_file_no_symlink(outputs, path.name)
        with stream:
            stream.write(content.encode("utf-8"))
    return f"/mnt/user-data/outputs/{path.name}"


@tool("read_conversation_file", parse_docstring=True)
def read_conversation_file(runtime: Runtime, filename: str, offset: int = 0, limit: int = 20000) -> dict:
    """Read a UTF-8 text upload from this conversation only, in bounded pages.

    Args:
        filename: Exact uploaded filename, without a directory.
        offset: Character offset to resume reading.
        limit: Maximum characters to return, up to 20000.
    """
    owner, thread_id = _scope(runtime)
    return _read_text(owner, thread_id, filename, offset=offset, limit=limit)


@tool("write_conversation_file", parse_docstring=True)
def write_conversation_file(runtime: Runtime, filename: str, content: str) -> str:
    """Save a UTF-8 text deliverable in this conversation's downloadable outputs.

    Args:
        filename: Output filename without a directory, such as summary.md or cleaned.csv.
        content: Complete UTF-8 text content, up to 100 KiB.
    """
    owner, thread_id = _scope(runtime)
    try:
        return _write_text(owner, thread_id, runtime.context["ndt_task_id"], filename, content)
    except FileVersionConflict:
        return file_version_error()
