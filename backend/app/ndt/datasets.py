"""Owner-scoped raw intake and confirmed waveform decoding, without analysis."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from collections.abc import AsyncIterable
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from app.ndt.dataset_schemas import DatasetPreview, DatasetResponse, DatasetValidationRequest
from app.ndt.repositories import NdtRepository
from app.ndt.services import NdtConflictError, NdtNotFoundError, NdtProjectService, _request_hash
from app.ndt.waveforms import preview_points, validate_waveform
from deerflow.config.paths import Paths
from deerflow.uploads.manager import normalize_filename, open_upload_file_no_symlink, validate_path_traversal


class DatasetTooLargeError(ValueError):
    """The configured raw intake limit was exceeded."""


class DatasetIntegrityError(RuntimeError):
    """A registered original is missing or does not match its manifest."""


class DatasetService:
    def __init__(self, *, owner: str, repository: NdtRepository, projects: NdtProjectService, paths: Paths, max_file_bytes: int | None):
        if not owner or (max_file_bytes is not None and max_file_bytes <= 0):
            raise ValueError("Authenticated owner and a positive upload limit are required.")
        self.owner = owner
        self.repository = repository
        self.projects = projects
        self.paths = paths
        self.max_file_bytes = max_file_bytes

    def _root(self) -> Path:
        root = self.paths.user_dir(self.owner) / "ndt" / "datasets"
        # This root is outside Project/thread/Agent writable directories. Reject
        # symlink/junction redirection rather than silently changing its identity.
        for path in (root, *root.parents):
            if path.is_symlink() or path.is_junction():
                raise DatasetIntegrityError("Dataset storage contains a redirected path.")
        return root

    async def import_raw(self, project_id: str, *, filename: str, chunks: AsyncIterable[bytes], key: str) -> DatasetResponse:
        if self.max_file_bytes is None:
            raise PermissionError("Dataset intake is disabled for this service consumer.")
        if os.getenv("NDT_DATASET_IMPORT_ENABLED", "true").lower() not in {"true", "1", "yes"}:
            raise NdtConflictError("Dataset import is disabled.")
        await self.projects.get_project(project_id)
        if any(ord(char) < 32 or ord(char) == 127 for char in filename):
            raise ValueError("Filename contains control characters.")
        filename = normalize_filename(filename)
        root = self._root()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        artifact_id = uuid4().hex
        staging = root / f".incoming-{artifact_id}"
        staging.mkdir(mode=0o700)
        raw = staging / "raw"
        try:
            _, handle = open_upload_file_no_symlink(staging, "raw")
            digest, size = hashlib.sha256(), 0
            with handle:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > self.max_file_bytes:
                        raise DatasetTooLargeError("Dataset exceeds the configured upload size limit.")
                    # Reuse the existing bounded upload write pattern. No parse
                    # or native work happens in the request loop.
                    for offset in range(0, len(chunk), 64 * 1024):
                        part = chunk[offset : offset + 64 * 1024]
                        handle.write(part)
                        digest.update(part)
                handle.flush()
                os.fsync(handle.fileno())
            now = datetime.now(UTC).isoformat()
            snapshot = DatasetResponse(
                dataset_id=uuid4().hex,
                project_id=project_id,
                raw_artifact_id=artifact_id,
                raw_sha256=digest.hexdigest(),
                size_bytes=size,
                filename=filename,
                version=1,
                parameters={},
                validation_status="invalid" if size == 0 else "needs_parameters",
                errors=["empty_file"] if size == 0 else ["U03_format_and_parameter_mapping_required"],
                created_at=now,
                updated_at=now,
            ).model_dump(mode="json")

            def publish() -> None:
                self._root()
                os.chmod(raw, stat.S_IRUSR)
                # Unique directory publication never replaces an existing raw file.
                destination = root / artifact_id
                if destination.exists():
                    raise DatasetIntegrityError("Raw object already exists.")
                if os.name == "posix":
                    fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                os.rename(staging, destination)
                if os.name == "posix":
                    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)

            result = await self.repository.import_dataset_idempotently(
                self.owner,
                project_id,
                idempotency_key=key,
                request_hash=_request_hash({"project_id": project_id, "filename": filename, "sha256": snapshot["raw_sha256"], "size_bytes": size}),
                snapshot=snapshot,
                publish_raw=publish,
            )
            return DatasetResponse.model_validate(result)
        finally:
            # Only this attempt's unpublished files. Published objects are retained
            # even on ambiguous DB failure; retries cannot overwrite/delete them.
            if raw.exists():
                os.chmod(raw, stat.S_IWRITE | stat.S_IREAD)
                raw.unlink()
            if staging.exists():
                staging.rmdir()

    async def get(self, project_id: str, dataset_id: str, *, version: int | None = None) -> DatasetResponse:
        await self.projects.get_project(project_id)
        row = await self.repository.get_dataset(self.owner, project_id, dataset_id)
        if row is None:
            raise NdtNotFoundError("Dataset not found.")
        snapshot = await self.repository.get_dataset_version(self.owner, project_id, dataset_id, version or row.revision)
        if snapshot is None:
            raise NdtNotFoundError("Dataset version not found.")
        return DatasetResponse.model_validate(snapshot)

    async def list(self, project_id: str, *, limit: int, offset: int) -> list[DatasetResponse]:
        await self.projects.get_project(project_id)
        rows = await self.repository.list_datasets(self.owner, project_id, limit=limit, offset=offset)
        return [await self.get(project_id, row.dataset_id, version=row.revision) for row in rows]

    async def raw_path(self, snapshot: DatasetResponse) -> Path:
        artifact = await self.repository.get_artifact(self.owner, snapshot.project_id, snapshot.raw_artifact_id)
        if artifact is None or artifact.state != "ready" or artifact.purpose != "dataset_raw":
            raise DatasetIntegrityError("Dataset original is unavailable.")
        expected_key = f"{snapshot.raw_artifact_id}/raw"
        if artifact.storage_key != expected_key or artifact.sha256 != snapshot.raw_sha256 or artifact.size_bytes != snapshot.size_bytes:
            raise DatasetIntegrityError("Dataset manifest does not match the registered original.")
        root = self._root()
        path = root / expected_key
        validate_path_traversal(path, root)

        def verify() -> None:
            try:
                if path.parent.is_symlink() or path.parent.is_junction():
                    raise DatasetIntegrityError("Dataset original path was redirected.")
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != snapshot.size_bytes:
                    raise DatasetIntegrityError("Dataset original size/type changed.")
                with path.open("rb") as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
                if digest != snapshot.raw_sha256:
                    raise DatasetIntegrityError("Dataset original hash changed.")
            except FileNotFoundError as exc:
                raise DatasetIntegrityError("Dataset original is missing.") from exc

        await asyncio.to_thread(verify)
        return path

    async def validate(self, project_id: str, dataset_id: str, body: DatasetValidationRequest, *, key: str) -> DatasetResponse:
        current = await self.get(project_id, dataset_id)
        snapshot = current.model_dump(mode="json")
        errors = ["empty_file"] if current.size_bytes == 0 else ["U03_format_and_parameter_mapping_required"]
        status = "invalid" if current.size_bytes == 0 else "needs_parameters"
        try:
            path = await self.raw_path(current)
            if body.waveform_format is not None:
                waveform, status, errors = await asyncio.to_thread(validate_waveform, path, current.size_bytes, body.waveform_format)
                snapshot.update(waveform=waveform.model_dump(mode="json") if waveform else None)
        except DatasetIntegrityError:
            status, errors = "invalid", ["raw_integrity_failed"]
            snapshot["waveform"] = None
        if body.waveform_format is None:
            snapshot["waveform"] = None
        snapshot.update(
            waveform_format=body.waveform_format.model_dump(mode="json") if body.waveform_format else None,
            source_format=body.waveform_format.kind if body.waveform_format else "unconfirmed",
            validator_version="waveform-v1" if body.waveform_format else "raw-intake-v1",
        )
        snapshot.update(version=body.expected_version + 1, parameters=body.model_dump(mode="json")["parameters"], validation_status=status, errors=errors, updated_at=datetime.now(UTC).isoformat())
        payload = body.model_dump(mode="json")
        if body.waveform_format is None:
            # Preserve pre-waveform validation retry hashes across upgrades.
            payload.pop("waveform_format")
        result = await self.repository.validate_dataset_idempotently(
            self.owner,
            project_id,
            dataset_id,
            expected_revision=body.expected_version,
            idempotency_key=key,
            request_hash=_request_hash({"project_id": project_id, "dataset_id": dataset_id, **payload}),
            snapshot=snapshot,
        )
        return DatasetResponse.model_validate(result)

    async def preview(self, project_id: str, dataset_id: str, *, version: int | None = None, record: int = 0, channel: int = 0, limit: int = 1024) -> DatasetPreview:
        snapshot = await self.get(project_id, dataset_id, version=version)
        path = await self.raw_path(snapshot)
        response = DatasetPreview(dataset_id=dataset_id, version=snapshot.version, record=record, channel=channel)
        if snapshot.waveform_format is None:
            return response
        if snapshot.validation_status != "valid" or snapshot.waveform is None:
            response.status = snapshot.validation_status
            response.reason = "Complete waveform validation before preview."
            return response
        points = await asyncio.to_thread(preview_points, path, snapshot.waveform_format, snapshot.waveform, record, channel, limit)
        response = DatasetPreview(
            dataset_id=dataset_id, version=snapshot.version, record=record, channel=channel, status="ready", points=points, reason="Sample-index decimation of original volts; time zero is record start, not trigger. Not an analysis result."
        )
        while len(response.model_dump_json().encode("utf-8")) > 128 * 1024:
            response.points = response.points[:-1:2] + response.points[-1:]
        return response
