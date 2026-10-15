"""Build and verify offline configuration releases without activating them."""

from __future__ import annotations

import argparse
import copy
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import uuid

import yaml

ROOT = Path(__file__).resolve().parents[1]
FORMAT = "ndt-config-release-v1"
REPLACEMENTS = (
    ("src.community.", "deerflow.community."),
    ("src.sandbox.", "deerflow.sandbox."),
    ("src.models.", "deerflow.models."),
    ("src.tools.", "deerflow.tools."),
)


def _hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _no_links(path: Path) -> None:
    for current in (path.absolute(), *path.absolute().parents):
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
            raise ValueError("Configuration release paths cannot contain links")


def _read_regular(path: Path, *, private: bool = False) -> bytes:
    _no_links(path)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ValueError("Expected an unlinked regular configuration file")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        actual = os.fstat(stream.fileno())
        if (actual.st_dev, actual.st_ino) != (before.st_dev, before.st_ino) or not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1:
            raise ValueError("Configuration file changed while opening")
        if private and os.name == "posix" and (actual.st_uid != os.geteuid() or stat.S_IMODE(actual.st_mode) & 0o077):
            raise ValueError("Release files must be private to the service account")
        return stream.read()


def _mapping(content: bytes) -> dict:
    data = yaml.safe_load(content.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Configuration must be a YAML mapping")
    return data


def _version(data: dict) -> int:
    value = data.get("config_version", 0)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("Invalid schema version")
    number = int(value)
    if number < 0:
        raise ValueError("Invalid schema version")
    return number


def validate_candidate(data: dict) -> None:
    """Use the actual schemas without reading dotenv/settings or resolving secrets."""
    previous = {name: os.environ.get(name) for name in ("PYTHON_DOTENV_DISABLED", "AGENT_BASE_SETTINGS_ENV_PATH")}
    os.environ["PYTHON_DOTENV_DISABLED"] = "true"
    os.environ.pop("AGENT_BASE_SETTINGS_ENV_PATH", None)
    try:
        harness = str(ROOT / "backend/packages/harness")
        if harness not in sys.path:
            sys.path.insert(0, harness)
        from deerflow.config.app_config import AppConfig

        _version(data)
        AppConfig.model_validate(data)
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def context_transform(data: dict, *, budget_only: bool) -> dict:
    config = copy.deepcopy(data)
    engineering = config.setdefault("memory", {}).setdefault("engineering", {})
    engineering.update(max_input_tokens=272000, reserve_output_tokens=8192, safety_margin_tokens=13600)
    if not budget_only:
        engineering.update(archive_enabled=True, recall_enabled=True, lifecycle_enabled=True,
            shadow_recall=True, extraction_enabled=False, distillation_enabled=False, background_concurrency=2)
    summary = config.setdefault("summarization", {})
    summary["trigger"] = None
    if not budget_only:
        summary.update(enabled=True, keep={"type": "messages", "value": 20}, trim_tokens_to_summarize=None)
    return config


def upgrade_transform(original: bytes, example: dict) -> dict:
    """Keep the existing v1 path migration and missing-only recursive merge."""
    user = _mapping(original)
    source_version, target_version = _version(user), _version(example)
    if source_version > target_version:
        return copy.deepcopy(user)
    if source_version < 1 <= target_version:
        # Apply the same provider-prefix migration only to provider declarations;
        # raw text replacement also corrupted credentials and unrelated settings.
        providers = [user.get("sandbox"), *user.get("models", []), *user.get("tools", [])]
        for provider in providers:
            if not isinstance(provider, dict) or not isinstance(provider.get("use"), str):
                continue
            for old, new in REPLACEMENTS:
                if provider["use"].startswith(old):
                    provider["use"] = new + provider["use"][len(old):]
                    break

    def merge(target: dict, source: dict) -> None:
        for key, value in source.items():
            if key not in target:
                target[key] = copy.deepcopy(value)
            elif isinstance(value, dict) and isinstance(target[key], dict):
                merge(target[key], value)

    merge(user, example)
    user["config_version"] = target_version
    return user


def _changed_fields(before: dict, after: dict, prefix: str = "") -> list[str]:
    result = []
    for key in after:
        field = f"{prefix}.{key}" if prefix else str(key)
        if key not in before:
            result.append(field)
        elif isinstance(before[key], dict) and isinstance(after[key], dict):
            result.extend(_changed_fields(before[key], after[key], field))
        elif before[key] != after[key]:
            result.append(field)
    return result


def _private_directory(path: Path) -> None:
    _no_links(path)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Release parent must be a real directory")
    if os.name == "posix" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077):
        raise ValueError("Release directory must be private to the service account")


def _write_new(path: Path, content: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        if os.name == "posix":
            os.fchmod(stream.fileno(), 0o600)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def verify(release: Path) -> dict:
    _private_directory(release)
    manifest = json.loads(_read_regular(release / "manifest.json", private=True))
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise ValueError("Unsupported release manifest")
    if (manifest.get("operation") not in {"upgrade", "context", "budget-only"}
            or type(manifest.get("schema_version")) is not int
            or type(manifest.get("in_place_requested")) is not bool
            or not isinstance(manifest.get("changed_fields"), list)
            or not all(isinstance(field, str) for field in manifest["changed_fields"])):
        raise ValueError("Invalid release audit metadata")
    created = datetime.datetime.fromisoformat(manifest["created_at"])
    if created.tzinfo is None or created.utcoffset() != datetime.timedelta(0):
        raise ValueError("Release timestamp must be UTC")
    source, candidate = (_read_regular(release / name, private=True) for name in ("source.yaml", "config.yaml"))
    if _hash(source) != manifest.get("source_sha256") or _hash(candidate) != manifest.get("candidate_sha256"):
        raise ValueError("Release checksum mismatch")
    _mapping(source)  # Old configurations need not pass today's schema.
    data = _mapping(candidate)
    validate_candidate(data)
    if _version(data) != manifest.get("schema_version"):
        raise ValueError("Release schema version mismatch")
    if not isinstance(manifest.get("release_id"), str) or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}", manifest["release_id"]):
        raise ValueError("Invalid release identifier")
    return manifest


def build_release(config_path: Path, *, operation: str, output_dir: Path | None = None,
                  example_path: Path | None = None, in_place: bool = False) -> Path:
    source_info = config_path.lstat()
    original = _read_regular(config_path)
    before = _mapping(original)
    if operation == "upgrade":
        candidate = upgrade_transform(original, _mapping(_read_regular(example_path or ROOT / "config.example.yaml")))
    elif operation in {"context", "budget-only"}:
        candidate = context_transform(before, budget_only=operation == "budget-only")
    else:
        raise ValueError("Unknown configuration operation")
    validate_candidate(candidate)
    content = yaml.safe_dump(candidate, allow_unicode=True, sort_keys=False).encode("utf-8")
    now = datetime.datetime.now(datetime.timezone.utc)
    identifier = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex}"
    release = output_dir or config_path.parent / "config-releases" / identifier
    _no_links(release)
    manifest = {
        "format": FORMAT, "release_id": identifier, "created_at": now.isoformat(),
        "operation": operation, "schema_version": _version(candidate),
        "source_sha256": _hash(original), "candidate_sha256": _hash(content),
        "changed_fields": _changed_fields(before, candidate), "in_place_requested": in_place,
    }
    metadata = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    parent = release.parent
    if not parent.exists():
        parent.mkdir(mode=0o700)  # Never create an unknown ancestor hierarchy.
        if os.name == "posix":
            parent.chmod(0o700)
    _private_directory(parent)
    release.mkdir(mode=0o700, exist_ok=False)
    try:
        if os.name == "posix":
            release.chmod(0o700)
        _write_new(release / "source.yaml", original)
        _write_new(release / "config.yaml", content)
        _write_new(release / "manifest.json", metadata)
        verify(release)
    except BaseException:
        for name in ("manifest.json", "config.yaml", "source.yaml"):
            (release / name).unlink(missing_ok=True)
        release.rmdir()
        raise
    if in_place:
        # Explicit compatibility for single-file bind mounts; the verified source
        # remains the exact rollback. Inode updates are not crash-atomic.
        _no_links(config_path)
        before_open = config_path.lstat()
        descriptor = os.open(config_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "r+b") as stream:
            actual = os.fstat(stream.fileno())
            if not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1 or (actual.st_dev, actual.st_ino) != (before_open.st_dev, before_open.st_ino):
                raise ValueError("Unsafe source configuration")
            if (actual.st_dev, actual.st_ino, actual.st_uid) != (source_info.st_dev, source_info.st_ino, source_info.st_uid):
                raise ValueError("Source configuration identity changed")
            if os.name == "posix" and actual.st_uid != os.geteuid():
                raise ValueError("In-place configuration must belong to the service account")
            if _hash(stream.read()) != manifest["source_sha256"]:
                raise ValueError("Source configuration changed; no in-place update performed")
            stream.seek(0)
            stream.write(content)
            stream.truncate()
            stream.flush()
            os.fsync(stream.fileno())
    return release


def print_release(release: Path, manifest: dict) -> None:
    print(f"release_id={manifest['release_id']}")
    print(f"candidate_sha256={manifest['candidate_sha256']}")
    print(f"source_sha256={manifest['source_sha256']}")
    print(f"candidate={release / 'config.yaml'}")
    print(f"rollback={release / 'source.yaml'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build")
    build.add_argument("--config", type=Path, required=True)
    build.add_argument("--operation", choices=("upgrade", "context", "budget-only"), required=True)
    build.add_argument("--example", type=Path)
    build.add_argument("--output-dir", type=Path)
    build.add_argument("--in-place", action="store_true", help="Explicit legacy inode update after a verified release is saved")
    check = commands.add_parser("verify")
    check.add_argument("release", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            release = args.release
        else:
            release = build_release(args.config, operation=args.operation, output_dir=args.output_dir,
                                    example_path=args.example, in_place=args.in_place)
        print_release(release, verify(release))
    except Exception as exc:
        print(f"configuration_release_failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
