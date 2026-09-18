"""Offline state-root copy with verification; never deletes the source.

Stop Gateway and workers first. Dry-run by default; --apply requires a new,
nonexistent destination. Public ordinary knowledge outside the state root must
be copied separately or keep its existing configured path.
"""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3


def manifest(root):
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"Linked storage requires a separate migration: {path}")
        if path.is_file():
            with path.open("rb") as handle:
                result[path.relative_to(root).as_posix()] = hashlib.file_digest(
                    handle, "sha256"
                ).hexdigest()
    return result


def migrate(source: Path, destination: Path, *, apply=False):
    source, destination = source.resolve(), destination.resolve()
    if (
        not source.is_dir()
        or destination.exists()
        or destination.is_relative_to(source)
        or source.is_relative_to(destination)
    ):
        raise ValueError(
            "Source must exist; destination must be new and outside the source tree."
        )
    before = manifest(source)
    if any(name.endswith(("-wal", "-shm", "-journal")) for name in before):
        raise ValueError(
            "SQLite sidecars found. Stop services and checkpoint/close SQLite before copying."
        )
    edits = []
    for meta in source.glob("users/*/projects/*/.project.json"):
        raw = json.loads(meta.read_text(encoding="utf-8"))
        expected = meta.parent
        path = Path(raw.get("root_path") or expected).resolve()
        if raw.get("root_kind") == "default" or path == expected:
            raw["root_kind"] = "default"
            raw["root_path"] = str(destination / expected.relative_to(source))
        elif path.is_relative_to(source / "users" / meta.parts[-4]):
            raw["root_path"] = str(destination / path.relative_to(source))
        else:
            raise ValueError(
                f"Custom external project root needs a separate plan: {meta}"
            )
        edits.append((meta.relative_to(source), raw))
    if apply:
        shutil.copytree(source, destination)
        if manifest(source) != before or manifest(destination) != before:
            raise ValueError(
                "Copy verification failed or source changed. Do not switch runtime roots."
            )
        for database in destination.rglob("*.db"):
            with database.open("rb") as handle:
                if handle.read(16) != b"SQLite format 3\x00":
                    continue
            with sqlite3.connect(
                database.as_uri() + "?mode=ro", uri=True
            ) as connection:
                if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise ValueError(f"Database integrity check failed: {database}")
        for relative, raw in edits:
            path = destination / relative
            temporary = path.with_suffix(".migration.tmp")
            temporary.write_text(
                json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            temporary.replace(path)
        # Source is retained for rollback; only project metadata changes in the copy.
        after = manifest(destination)
        changed = {relative.as_posix() for relative, _ in edits}
        if any(
            after.get(name) != digest
            for name, digest in before.items()
            if name not in changed
        ):
            raise ValueError("Non-metadata files changed; do not switch runtime roots.")
    return {
        "applied": apply,
        "files_verified": len(before),
        "projects": len(edits),
        "source": str(source),
        "destination": str(destination),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--apply", action="store_true")
    arguments = parser.parse_args()
    print(
        json.dumps(
            migrate(arguments.source, arguments.destination, apply=arguments.apply),
            ensure_ascii=False,
            indent=2,
        )
    )
