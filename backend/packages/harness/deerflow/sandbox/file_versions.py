"""Server-owned expected versions, propagated to the actual write boundary."""

import hashlib
import json
import os
import stat
from contextvars import ContextVar
from pathlib import Path

from deerflow.filesystem import io_path

approved_file_versions = ContextVar("approved_file_versions", default=None)


class FileVersionConflict(ValueError):
    pass


def file_version_error() -> str:
    return json.dumps({"status": "blocked", "error_code": "resource_version_changed", "effect_status": "not_started", "error": "File changed after approval; no write was performed. Reconfirm the current version."})


def local_file_version(path: str | Path) -> str:
    path = io_path(path)
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        return "absent"
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise PermissionError("Only regular files with one hard link may be versioned")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise FileVersionConflict("File changed during version read")
        value = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())
        if (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise FileVersionConflict("File changed during version read")
        current = os.lstat(path)
        if (after.st_dev, after.st_ino) != (current.st_dev, current.st_ino):
            raise FileVersionConflict("File replaced during version read")
    return value


def check_approved_file_version(sandbox, path: str) -> None:
    expected = approved_file_versions.get()
    if expected is None:
        return  # Legacy tools without the NDT execution controller retain their policy.
    key = (sandbox.id, path)
    if key not in expected or sandbox.file_version(path) != expected[key]:
        raise FileVersionConflict("File version changed; the write was not started")
