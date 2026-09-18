"""Immutable execution evidence stored outside writable Project directories."""

import hashlib
import json
import os
import stat
from pathlib import Path

from app.ndt.datasets import DatasetIntegrityError


def analysis_root(paths, owner: str) -> Path:
    root = paths.user_dir(owner) / "ndt" / "analyses"
    for parent in (root, *root.parents):
        if parent.is_symlink() or parent.is_junction():
            raise DatasetIntegrityError("Analysis storage was redirected.")
    return root


def store_execution(paths, owner: str, analysis: str, attempt: str, execution: dict) -> dict:
    key = f"{analysis}/{attempt}/execution.json"
    path = analysis_root(paths, owner) / key
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(execution, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
    with path.open("xb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    path.chmod(stat.S_IREAD)
    return {"storage_key": key, "sha256": hashlib.sha256(content).hexdigest(), "size_bytes": len(content)}


def load_execution(paths, owner: str, analysis: str, attempt: str, artifact) -> dict:
    key = f"{analysis}/{attempt}/execution.json"
    if artifact.purpose != "analysis_execution" or artifact.state != "ready" or artifact.storage_key != key or not 0 < artifact.size_bytes <= 1048576:
        raise DatasetIntegrityError("Execution artifact is unavailable.")
    root = analysis_root(paths, owner)
    path = root / key
    try:
        if path.parent.is_symlink() or path.parent.is_junction() or path.parent.parent.is_symlink() or path.parent.parent.is_junction():
            raise DatasetIntegrityError("Execution artifact was redirected.")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != artifact.size_bytes:
            raise DatasetIntegrityError("Execution artifact changed.")
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != artifact.sha256:
            raise DatasetIntegrityError("Execution artifact changed.")
        return json.loads(content)
    except (OSError, ValueError) as exc:
        raise DatasetIntegrityError("Execution artifact is unreadable.") from exc
