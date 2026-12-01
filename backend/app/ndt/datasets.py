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

from app.ndt.dataset_schemas import DatasetCompanion, DatasetPreview, DatasetResponse, DatasetValidationRequest, PairSoftwareId, RawDatasetPreview
from app.ndt.repositories import NdtRepository
from app.ndt.services import NdtConflictError, NdtNotFoundError, NdtProjectService, _request_hash
from app.ndt.software_inputs import iae_metadata, pair_metadata, paired_waveform_preview, telegraphpole_metadata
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

    async def import_pair(
        self, project_id: str, *, filename: str, chunks: AsyncIterable[bytes], metadata_filename: str, metadata: bytes,
        key: str, software_id: PairSoftwareId | None = None, expected_raw_sha256: str | None = None,
    ) -> DatasetResponse:
        filename, metadata_filename = normalize_filename(filename), normalize_filename(metadata_filename)
        if Path(filename).suffix.lower() != ".bin" or Path(metadata_filename).suffix.lower() != ".oac3" or Path(filename).stem != Path(metadata_filename).stem:
            raise ValueError("请选择同名的 .bin 与 .oac3 文件。")
        if not 0 < len(metadata) <= 65536:
            raise ValueError("OAC3 文件应为 1–65536 字节。")
        return await self.import_raw(project_id, filename=filename, chunks=chunks, key=key, companion=(metadata_filename, metadata),
                                     software_id=software_id, expected_raw_sha256=expected_raw_sha256)

    async def import_raw(
        self, project_id: str, *, filename: str, chunks: AsyncIterable[bytes], key: str,
        companion: tuple[str, bytes] | None = None, software_id: PairSoftwareId | None = None, expected_raw_sha256: str | None = None,
    ) -> DatasetResponse:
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
        metadata_path = staging / "metadata"
        try:
            _, handle = open_upload_file_no_symlink(staging, "raw")
            digest, size = hashlib.sha256(), 0
            with handle:
                async for chunk in chunks:
                    size += len(chunk)
                    if size + (len(companion[1]) if companion else 0) > self.max_file_bytes:
                        raise DatasetTooLargeError("Dataset exceeds the configured upload size limit.")
                    # Reuse the existing bounded upload write pattern. No parse
                    # or native work happens in the request loop.
                    for offset in range(0, len(chunk), 64 * 1024):
                        part = chunk[offset : offset + 64 * 1024]
                        handle.write(part)
                        digest.update(part)
                handle.flush()
                os.fsync(handle.fileno())
            companion_info = None
            if expected_raw_sha256 and digest.hexdigest() != expected_raw_sha256:
                raise DatasetIntegrityError("留存的 BIN 原件已改变，请重新上传。")
            software_metadata = {}
            manifest = None
            source_format, validator_version = "unconfirmed", "raw-intake-v1"
            if companion is not None:
                source_format, validator_version, software_metadata = pair_metadata(companion[1], size, software_id=software_id)
                companion_info = DatasetCompanion(artifact_id=uuid4().hex, filename=companion[0], sha256=hashlib.sha256(companion[1]).hexdigest(), size_bytes=len(companion[1]))
                _, metadata_handle = open_upload_file_no_symlink(staging, "metadata")
                with metadata_handle:
                    metadata_handle.write(companion[1])
                    metadata_handle.flush()
                    os.fsync(metadata_handle.fileno())
                manifest = _request_hash({"format": source_format, "bin_sha256": digest.hexdigest(), "oac3_sha256": companion_info.sha256})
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
                validation_status="valid" if companion_info else ("invalid" if size == 0 else "needs_parameters"),
                errors=[] if companion_info else (["empty_file"] if size == 0 else ["U03_format_and_parameter_mapping_required"]),
                source_format=source_format,
                validator_version=validator_version,
                companion=companion_info,
                input_manifest_sha256=manifest,
                software_metadata=software_metadata,
                created_at=now,
                updated_at=now,
            ).model_dump(mode="json")

            def publish() -> None:
                self._root()
                os.chmod(raw, stat.S_IRUSR)
                if companion_info:
                    os.chmod(metadata_path, stat.S_IRUSR)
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
                request_hash=_request_hash({
                    "project_id": project_id, "filename": filename, "sha256": snapshot["raw_sha256"], "size_bytes": size,
                    **({"companion_filename": companion_info.filename, "input_manifest_sha256": manifest} if companion_info else {}),
                }),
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
            if metadata_path.exists():
                os.chmod(metadata_path, stat.S_IWRITE | stat.S_IREAD)
                metadata_path.unlink()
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
        path = await self._original_path(snapshot.project_id, snapshot.raw_artifact_id, f"{snapshot.raw_artifact_id}/raw", snapshot.raw_sha256, snapshot.size_bytes, "dataset_raw")
        if snapshot.companion:
            await self.companion_path(snapshot)
        return path

    async def companion_path(self, snapshot: DatasetResponse) -> Path:
        if snapshot.companion is None:
            raise DatasetIntegrityError("Dataset has no companion original.")
        item = snapshot.companion
        expected = _request_hash({"format": snapshot.source_format, "bin_sha256": snapshot.raw_sha256, "oac3_sha256": item.sha256})
        if snapshot.input_manifest_sha256 != expected:
            raise DatasetIntegrityError("Dataset input manifest changed.")
        return await self._original_path(snapshot.project_id, item.artifact_id, f"{snapshot.raw_artifact_id}/metadata", item.sha256, item.size_bytes, "dataset_companion")

    async def _original_path(self, project_id: str, artifact_id: str, expected_key: str, sha256: str, size_bytes: int, purpose: str) -> Path:
        artifact = await self.repository.get_artifact(self.owner, project_id, artifact_id)
        if artifact is None or artifact.state != "ready" or artifact.purpose != purpose:
            raise DatasetIntegrityError("Dataset original is unavailable.")
        if artifact.storage_key != expected_key or artifact.sha256 != sha256 or artifact.size_bytes != size_bytes:
            raise DatasetIntegrityError("Dataset manifest does not match the registered original.")
        root = self._root()
        path = root / expected_key
        validate_path_traversal(path, root)

        def verify() -> None:
            try:
                if path.parent.is_symlink() or path.parent.is_junction():
                    raise DatasetIntegrityError("Dataset original path was redirected.")
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size_bytes:
                    raise DatasetIntegrityError("Dataset original size/type changed.")
                with path.open("rb") as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
                if digest != sha256:
                    raise DatasetIntegrityError("Dataset original hash changed.")
            except FileNotFoundError as exc:
                raise DatasetIntegrityError("Dataset original is missing.") from exc

        await asyncio.to_thread(verify)
        return path

    async def validate(self, project_id: str, dataset_id: str, body: DatasetValidationRequest, *, key: str) -> DatasetResponse:
        current = await self.get(project_id, dataset_id)
        if current.companion and body.waveform_format is not None:
            raise ValueError("成对软件原件须沿用入库格式校验，采样单位尚待确认。")
        snapshot = current.model_dump(mode="json")
        errors = ["empty_file"] if current.size_bytes == 0 else ["U03_format_and_parameter_mapping_required"]
        status = "invalid" if current.size_bytes == 0 else "needs_parameters"
        try:
            path = await self.raw_path(current)
            if current.companion:
                metadata_path = await self.companion_path(current)
                validator = iae_metadata if current.source_format == "iae-oac3-bin-v1" else telegraphpole_metadata
                snapshot["software_metadata"] = await asyncio.to_thread(lambda: validator(metadata_path.read_bytes(), current.size_bytes))
                status, errors = "valid", []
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
            source_format=current.source_format if current.companion else (body.waveform_format.kind if body.waveform_format else "unconfirmed"),
            validator_version=current.validator_version if current.companion else ("waveform-v1" if body.waveform_format else "raw-intake-v1"),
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

    async def raw_preview(
        self, project_id: str, dataset_id: str, *, version: int | None = None, record: int = 0,
        channel: int = 0, limit: int = 1024, start_sample: int = 0, end_sample: int | None = None,
    ) -> RawDatasetPreview:
        snapshot = await self.get(project_id, dataset_id, version=version)
        validators = {"telegraphpole-oac3-bin-v1": telegraphpole_metadata, "iae-oac3-bin-v1": iae_metadata}
        validator = validators.get(snapshot.source_format)
        if validator is None or snapshot.validation_status != "valid":
            raise ValueError("此数据尚未确认原始波形布局。")
        path = await self.raw_path(snapshot)
        companion = await self.companion_path(snapshot)
        metadata = await asyncio.to_thread(validator, await asyncio.to_thread(companion.read_bytes), snapshot.size_bytes)
        points = await asyncio.to_thread(
            paired_waveform_preview, path, metadata, record, channel, limit,
            start_sample=start_sample, end_sample=end_sample,
        )
        return RawDatasetPreview(dataset_id=dataset_id, version=snapshot.version, record=record, channel=channel,
                                 records=metadata["records"], channels=metadata["channels"], points_per_record=metadata["points_per_record"], points=points)

    async def preview(self, project_id: str, dataset_id: str, *, version: int | None = None, record: int = 0, channel: int = 0, limit: int = 1024) -> DatasetPreview:
        snapshot = await self.get(project_id, dataset_id, version=version)
        path = await self.raw_path(snapshot)
        response = DatasetPreview(dataset_id=dataset_id, version=snapshot.version, record=record, channel=channel)
        if snapshot.source_format == "iae-oac3-bin-v1":
            response.reason = "可在软件工作台查看 IAE 原始波形及分析完成后的等值线图。"
            return response
        if snapshot.companion:
            response.reason = "请在软件操作中查看原始幅值波形；采样与幅值单位尚未确认。"
            return response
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
