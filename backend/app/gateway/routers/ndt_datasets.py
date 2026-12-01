"""Streaming raw Dataset intake, versioned metadata and authorized downloads."""

import asyncio
import errno
from pathlib import Path
from typing import Annotated, NoReturn

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.exc import OperationalError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.gateway.routers.ndt_projects import IdempotencyKey, _raise_domain_error, get_ndt_service
from app.gateway.routers.uploads import _get_upload_limits
from app.ndt.dataset_schemas import MAX_RAW_PREVIEW_POINTS, DatasetPreview, DatasetResponse, DatasetValidationRequest, RawDatasetPreview
from app.ndt.datasets import DatasetIntegrityError, DatasetService, DatasetTooLargeError
from app.ndt.demo_results import DemoCalculateRequest, DemoResultResponse, DemoResultService, DemoResultSummary
from app.ndt.repositories import NdtRepository
from app.ndt.waveforms import export_csv
from deerflow.config.app_config import get_app_config
from deerflow.config.paths import get_paths
from deerflow.persistence.engine import get_session_factory
from deerflow.runtime.user_context import get_effective_user_id

router = APIRouter(prefix="/api/ndt/projects/{project_id}/datasets", tags=["ndt"])
demo_router = APIRouter(prefix="/api/ndt/projects/{project_id}/demo-results", tags=["ndt"])


def get_dataset_service() -> DatasetService:
    factory = get_session_factory()
    if factory is None:
        raise HTTPException(status_code=503, detail="NDT persistence is not available.")
    limits = _get_upload_limits(get_app_config())
    return DatasetService(owner=get_effective_user_id(), repository=NdtRepository(factory), projects=get_ndt_service(), paths=get_paths(), max_file_bytes=min(limits.max_file_size, limits.max_total_size))


def _error(exc: Exception) -> NoReturn:
    if isinstance(exc, DatasetTooLargeError):
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    if isinstance(exc, DatasetIntegrityError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if isinstance(exc, (OSError, OperationalError)):
        status = 507 if isinstance(exc, OSError) and exc.errno in {errno.ENOSPC, errno.EDQUOT} else 503
        raise HTTPException(status_code=status, detail="Dataset storage unavailable; retry the same request.") from exc
    _raise_domain_error(exc)


@demo_router.post("", response_model=DemoResultResponse)
async def calculate_demo_result(project_id: str, body: DemoCalculateRequest) -> DemoResultResponse:
    try:
        return await DemoResultService(get_dataset_service()).calculate(project_id, body)
    except Exception as exc:
        _error(exc)


@demo_router.get("", response_model=list[DemoResultSummary])
async def list_demo_results(
    project_id: str,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[DemoResultSummary]:
    try:
        return await DemoResultService(get_dataset_service()).list(project_id, limit=limit, offset=offset)
    except Exception as exc:
        _error(exc)


@demo_router.get("/{result_id}", response_model=DemoResultResponse)
async def read_demo_result(project_id: str, result_id: str) -> DemoResultResponse:
    try:
        return await DemoResultService(get_dataset_service()).get(project_id, result_id)
    except Exception as exc:
        _error(exc)


@router.post("", response_model=DatasetResponse)
async def import_dataset(project_id: str, request: Request, idempotency_key: IdempotencyKey, filename: Annotated[str, Query(min_length=1, max_length=255)]) -> DatasetResponse:
    """One application/octet-stream original; never multipart-to-Markdown."""
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/octet-stream":
        raise HTTPException(status_code=415, detail="Send one raw application/octet-stream body.")
    if request.headers.get("content-encoding", "identity").lower() != "identity":
        raise HTTPException(status_code=415, detail="Encoded request bodies are not supported.")
    try:
        service = get_dataset_service()
        return await service.import_raw(project_id, filename=filename, chunks=request.stream(), key=idempotency_key)
    except Exception as exc:
        _error(exc)


@router.get("", response_model=list[DatasetResponse])
async def list_datasets(project_id: str, limit: Annotated[int, Query(ge=1, le=100)] = 50, offset: Annotated[int, Query(ge=0)] = 0) -> list[DatasetResponse]:
    try:
        return await get_dataset_service().list(project_id, limit=limit, offset=offset)
    except Exception as exc:
        _error(exc)


@router.post("/pair", response_model=DatasetResponse)
async def import_dataset_pair(
    project_id: str, request: Request, idempotency_key: IdempotencyKey,
    software_id: Annotated[str | None, Query(pattern=r"^[a-z][a-z0-9_-]{0,79}$")] = None,
    resume_dataset_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    resume_version: Annotated[int | None, Query(ge=1)] = None,
) -> DatasetResponse:
    """Bounded, authenticated two-file intake; both originals publish together."""
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "multipart/form-data" or request.headers.get("content-encoding", "identity").lower() != "identity":
        raise HTTPException(status_code=415, detail="请选择 BIN 与 OAC3 成对上传。")
    form = None
    try:
        service = get_dataset_service()
        await service.projects.get_project(project_id)
        if service.max_file_bytes is None:
            raise PermissionError("Dataset intake is disabled.")
        if (resume_dataset_id is None) != (resume_version is None):
            raise ValueError("补传配套原件时必须同时指定数据和版本。")
        previous = None
        previous_path = None
        missing = None
        if resume_dataset_id is not None:
            previous = await service.get(project_id, resume_dataset_id)
            extension = Path(previous.filename).suffix.lower()
            if previous.version != resume_version or previous.companion or extension not in {".bin", ".oac3"}:
                raise DatasetIntegrityError("留存原件的版本或配对状态已改变。")
            previous_path = await service.raw_path(previous)
            missing = "metadata" if extension == ".bin" else "bin"

        async def bounded():
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > service.max_file_bytes + 81920:
                    # MultiPartParser closes temporary files on this exception.
                    raise MultiPartException("pair_too_large")
                yield chunk

        form = await MultiPartParser(request.headers, bounded(), max_files=2, max_fields=0, max_part_size=65536).parse()
        fields = list(form.multi_items())
        expected_fields = {missing} if missing else {"bin", "metadata"}
        if len(fields) != len(expected_fields) or {key for key, _ in fields} != expected_fields or not all(isinstance(value, UploadFile) for _, value in fields):
            raise ValueError("成对上传必须包含 bin 和 metadata 两个文件。")
        binary, metadata = form.get("bin"), form.get("metadata")
        bin_size = (binary.size or 0) if binary else previous.size_bytes
        metadata_size = (metadata.size or 0) if metadata else previous.size_bytes
        if bin_size + metadata_size > service.max_file_bytes:
            raise DatasetTooLargeError("成对文件总大小超过上传限制。")
        if not 0 < metadata_size <= 65536:
            raise ValueError("OAC3 文件应为 1–65536 字节。")

        async def chunks():
            if binary:
                while chunk := await binary.read(65536):
                    yield chunk
            else:
                with previous_path.open("rb") as handle:
                    while chunk := await asyncio.to_thread(handle.read, 65536):
                        yield chunk

        if software_id and software_id not in ("iae", "telegraphpole"):
            from app.ndt.software import SoftwareCatalog

            package, _ = await asyncio.to_thread(SoftwareCatalog().get, software_id)
            pair_formats = {source for operation in package.operations if operation.requires_companion for source in operation.input_formats}
            validators = {"iae-oac3-bin-v1": "iae", "telegraphpole-oac3-bin-v1": "telegraphpole"}
            compatible = pair_formats & validators.keys()
            if not compatible:
                raise ValueError("请先选择可复用的配对原件格式。")
            software_id = validators[next(iter(compatible))] if len(compatible) == 1 else None

        return await service.import_pair(
            project_id, filename=(binary.filename or "") if binary else previous.filename, chunks=chunks(),
            metadata_filename=(metadata.filename or "") if metadata else previous.filename,
            metadata=await metadata.read(65537) if metadata else await asyncio.to_thread(previous_path.read_bytes),
            key=idempotency_key, software_id=software_id, expected_raw_sha256=previous.raw_sha256 if not binary else None,
        )
    except MultiPartException as exc:
        raise HTTPException(status_code=413 if exc.message == "pair_too_large" else 422, detail="成对上传过大或格式不正确。") from exc
    except Exception as exc:
        _error(exc)
    finally:
        if form is not None:
            await form.close()


@router.get("/{dataset_id}", response_model=DatasetResponse)
async def get_dataset(project_id: str, dataset_id: str, version: Annotated[int | None, Query(ge=1)] = None) -> DatasetResponse:
    try:
        return await get_dataset_service().get(project_id, dataset_id, version=version)
    except Exception as exc:
        _error(exc)


@router.post("/{dataset_id}/validate", response_model=DatasetResponse)
async def validate_dataset(project_id: str, dataset_id: str, body: DatasetValidationRequest, idempotency_key: IdempotencyKey) -> DatasetResponse:
    try:
        return await get_dataset_service().validate(project_id, dataset_id, body, key=idempotency_key)
    except Exception as exc:
        _error(exc)


@router.get("/{dataset_id}/preview", response_model=DatasetPreview)
async def preview_dataset(
    project_id: str, dataset_id: str, version: Annotated[int | None, Query(ge=1)] = None, record: Annotated[int, Query(ge=0)] = 0, channel: Annotated[int, Query(ge=0, le=1)] = 0, limit: Annotated[int, Query(ge=2, le=2048)] = 1024
) -> DatasetPreview:
    try:
        return await get_dataset_service().preview(project_id, dataset_id, version=version, record=record, channel=channel, limit=limit)
    except Exception as exc:
        _error(exc)


@router.get("/{dataset_id}/exchange")
async def download_exchange(project_id: str, dataset_id: str, version: Annotated[int | None, Query(ge=1)] = None) -> StreamingResponse:
    try:
        service = get_dataset_service()
        snapshot = await service.get(project_id, dataset_id, version=version)
        if snapshot.validation_status != "valid" or snapshot.waveform is None or snapshot.source_format != "bin-oac-f32le-v1":
            raise HTTPException(status_code=409, detail="Exchange export requires a validated BIN revision.")
        path = await service.raw_path(snapshot)
        return StreamingResponse(
            export_csv(path, snapshot.waveform),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{snapshot.dataset_id}-v{snapshot.version}.csv"', "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )
    except Exception as exc:
        _error(exc)


@router.get("/{dataset_id}/raw-preview", response_model=RawDatasetPreview)
async def raw_preview_dataset(
    project_id: str, dataset_id: str, version: Annotated[int | None, Query(ge=1)] = None,
    record: Annotated[int, Query(ge=0)] = 0, channel: Annotated[int, Query(ge=0, le=1)] = 0,
    limit: Annotated[int, Query(ge=4, le=MAX_RAW_PREVIEW_POINTS)] = 1024,
    start_sample: Annotated[int, Query(ge=0)] = 0, end_sample: Annotated[int | None, Query(ge=1)] = None,
) -> RawDatasetPreview:
    try:
        return await get_dataset_service().raw_preview(
            project_id, dataset_id, version=version, record=record, channel=channel, limit=limit,
            start_sample=start_sample, end_sample=end_sample,
        )
    except Exception as exc:
        _error(exc)


@router.get("/{dataset_id}/raw")
async def download_dataset(project_id: str, dataset_id: str) -> FileResponse:
    try:
        service = get_dataset_service()
        snapshot = await service.get(project_id, dataset_id)
        path = await service.raw_path(snapshot)
        return FileResponse(path, media_type="application/octet-stream", filename=snapshot.filename, headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store", "X-Content-SHA256": snapshot.raw_sha256})
    except Exception as exc:
        _error(exc)


@router.get("/{dataset_id}/companion")
async def download_companion(project_id: str, dataset_id: str, version: Annotated[int | None, Query(ge=1)] = None) -> FileResponse:
    try:
        service = get_dataset_service()
        snapshot = await service.get(project_id, dataset_id, version=version)
        path = await service.companion_path(snapshot)
        return FileResponse(
            path, media_type="application/octet-stream", filename=snapshot.companion.filename,
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store", "X-Content-SHA256": snapshot.companion.sha256},
        )
    except Exception as exc:
        _error(exc)
