"""Immutable execution evidence stored outside writable Project directories."""

import hashlib
import json
import os
import stat
from io import BytesIO
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from PIL import Image

from app.ndt.datasets import DatasetIntegrityError

MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_IMAGE_EDGE = 4096
IMAGE_FILES = {"original": ("result.bmp", "image/bmp"), "preview": ("preview.png", "image/png")}


class InvalidAnalysisImage(ValueError):
    """The native output could not be accepted as an image."""


def analysis_root(paths, owner: str) -> Path:
    root = paths.user_dir(owner) / "ndt" / "analyses"
    for parent in (root, *root.parents):
        if parent.is_symlink() or parent.is_junction():
            raise DatasetIntegrityError("Analysis storage was redirected.")
    return root


def store_execution(paths, owner: str, analysis: str, attempt: str, execution: dict) -> dict:
    key = f"{analysis}/{attempt}/execution.json"
    content = json.dumps(execution, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
    return _store_bytes(paths, owner, key, content)


def _store_bytes(paths, owner: str, key: str, content: bytes) -> dict:
    path = analysis_root(paths, owner) / key
    _check_storage_parents(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    path.chmod(stat.S_IREAD)
    return {"storage_key": key, "sha256": hashlib.sha256(content).hexdigest(), "size_bytes": len(content)}


def load_execution(paths, owner: str, analysis: str, attempt: str, artifact) -> dict:
    key = f"{analysis}/{attempt}/execution.json"
    try:
        return json.loads(_load_bytes(paths, owner, key, "analysis_execution", artifact, 1048576))
    except ValueError as exc:
        raise DatasetIntegrityError("Execution artifact is unreadable.") from exc


def _check_storage_parents(path: Path) -> None:
    for parent in (path.parent, path.parent.parent):
        if parent.is_symlink() or parent.is_junction():
            raise DatasetIntegrityError("Analysis artifact storage was redirected.")


def _read_bounded(path: Path, limit: int) -> bytes:
    _check_storage_parents(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
        raise DatasetIntegrityError("Analysis artifact is not a bounded regular file.")
    with path.open("rb") as handle:
        content = handle.read(info.st_size + 1)
    if len(content) != info.st_size:
        raise DatasetIntegrityError("Analysis artifact changed.")
    return content


def _load_bytes(paths, owner: str, key: str, purpose: str, artifact, limit: int) -> bytes:
    if artifact.purpose != purpose or artifact.state != "ready" or artifact.storage_key != key or not 0 < artifact.size_bytes <= limit:
        raise DatasetIntegrityError("Analysis artifact is unavailable.")
    try:
        content = _read_bounded(analysis_root(paths, owner) / key, artifact.size_bytes)
    except OSError as exc:
        raise DatasetIntegrityError("Analysis artifact is unreadable.") from exc
    if len(content) != artifact.size_bytes or hashlib.sha256(content).hexdigest() != artifact.sha256:
        raise DatasetIntegrityError("Analysis artifact changed.")
    return content


def store_analysis_images(paths, owner: str, analysis: str, attempt: str, basename: str | None, expected_size: tuple[int, int] | None = None) -> tuple[dict, list[dict]]:
    if basename != IMAGE_FILES["original"][0]:
        raise InvalidAnalysisImage("Unexpected native image name.")
    try:
        root = analysis_root(paths, owner)
        original = _read_bounded(root / analysis / attempt / "native" / basename, MAX_IMAGE_BYTES)
        with Image.open(BytesIO(original), formats=["BMP"]) as image:
            width, height = image.size
            if not (1 <= width <= MAX_IMAGE_EDGE and 1 <= height <= MAX_IMAGE_EDGE):
                raise InvalidAnalysisImage("Native image dimensions exceed the supported range.")
            if expected_size is not None and image.size != expected_size:
                raise InvalidAnalysisImage("Native image dimensions differ from the requested settings.")
            image.load()
            with BytesIO() as preview:
                image.convert("RGB").save(preview, format="PNG")
                encoded_preview = preview.getvalue()
    except (DatasetIntegrityError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise InvalidAnalysisImage("Native output is not a readable BMP image.") from exc
    if len(encoded_preview) > MAX_IMAGE_BYTES:
        raise InvalidAnalysisImage("PNG preview exceeds the file size limit.")

    manifest = {}
    rows = []
    for kind, content in (("original", original), ("preview", encoded_preview)):
        name, mime_type = IMAGE_FILES[kind]
        stored = _store_bytes(paths, owner, f"{analysis}/{attempt}/{name}", content)
        artifact_id = uuid5(NAMESPACE_URL, f"ndt-execution-image:{attempt}:{kind}").hex
        rows.append({"artifact_id": artifact_id, "purpose": f"analysis_image_{kind}", "mime_type": mime_type, **stored})
        manifest[kind] = {"artifact_id": artifact_id, "mime_type": mime_type, "width": width, "height": height, "sha256": stored["sha256"], "size_bytes": stored["size_bytes"]}
    manifest["preview"]["derived_from_artifact_id"] = manifest["original"]["artifact_id"]
    return manifest, rows


def load_analysis_image(paths, owner: str, analysis: str, attempt: str, kind: str, artifact, manifest: dict) -> bytes:
    name, mime_type = IMAGE_FILES[kind]
    if any(getattr(artifact, field) != manifest.get(field) for field in ("artifact_id", "sha256", "size_bytes", "mime_type")) or artifact.mime_type != mime_type:
        raise DatasetIntegrityError("Analysis image no longer matches its execution artifact.")
    return _load_bytes(paths, owner, f"{analysis}/{attempt}/{name}", f"analysis_image_{kind}", artifact, MAX_IMAGE_BYTES)
