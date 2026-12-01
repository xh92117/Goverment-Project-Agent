"""Authenticated capability discovery and fail-closed analysis admission."""

import hashlib
import json
from typing import Annotated, Literal, NoReturn

from fastapi import APIRouter, HTTPException, Query, Response

from app.gateway.routers.ndt_datasets import _error, get_dataset_service
from app.gateway.routers.ndt_projects import IdempotencyKey
from app.ndt.analysis import AnalysisAdmissionError, AnalysisCancelRequest, AnalysisCapabilities, AnalysisService, AnalysisStatus, AnalysisSubmitRequest
from app.ndt.schemas import NdtAnalysisPublishRequest, NdtPublishedAnalysisResultResponse
from app.ndt.software import SoftwareMatchRequest, SoftwarePreflightRequest, SoftwareService
from deerflow.runtime.user_context import get_effective_user_id

router = APIRouter(prefix="/api/ndt", tags=["ndt"])


def get_analysis_service() -> AnalysisService:
    return AnalysisService(get_dataset_service())


def get_software_service() -> SoftwareService:
    return SoftwareService(get_dataset_service())


def _raise_admission_error(exc: AnalysisAdmissionError) -> NoReturn:
    detail = {"code": exc.code, "blockers": exc.blockers}
    if exc.code == "project_method_conflict" and exc.blockers:
        detail["message"] = exc.blockers[0]
    raise HTTPException(status_code=503 if exc.code == "analysis_unavailable" else 409, detail=detail) from exc


@router.get("/projects/{project_id}/software")
async def list_software(project_id: str, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_software_service().list(project_id)
    except Exception as exc:
        _error(exc)


@router.get("/projects/{project_id}/software/{software_id}/sop")
async def read_software_sop(
    project_id: str,
    software_id: str,
    response: Response,
    version: Annotated[str, Query(min_length=1, max_length=40)],
    package_sha256: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    operation_id: Annotated[str, Query(pattern=r"^[a-z][a-z0-9_-]{0,79}$")],
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_software_service().sop(project_id, software_id, version, package_sha256, operation_id)
    except Exception as exc:
        _error(exc)


@router.post("/projects/{project_id}/software/match")
async def match_software(project_id: str, body: SoftwareMatchRequest, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_software_service().match(project_id, body)
    except Exception as exc:
        _error(exc)


@router.post("/projects/{project_id}/software/preflight")
async def preflight_software(project_id: str, body: SoftwarePreflightRequest, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_software_service().preflight(project_id, body)
    except Exception as exc:
        _error(exc)


@router.get("/capabilities", response_model=AnalysisCapabilities)
async def get_capabilities(response: Response) -> AnalysisCapabilities:
    get_effective_user_id()
    response.headers["Cache-Control"] = "private, no-store"
    return await AnalysisService.capabilities()


@router.post("/projects/{project_id}/analyses", status_code=202, response_model=AnalysisStatus, responses={409: {"description": "Input is not valid for analysis"}, 503: {"description": "No verified analysis software is available"}})
async def submit_analysis(project_id: str, body: AnalysisSubmitRequest, idempotency_key: IdempotencyKey, response: Response) -> AnalysisStatus:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_analysis_service().submit(project_id, body, key=idempotency_key)
    except AnalysisAdmissionError as exc:
        _raise_admission_error(exc)
    except Exception as exc:
        _error(exc)


@router.get("/projects/{project_id}/analyses", response_model=list[AnalysisStatus])
async def list_analyses(project_id: str, response: Response, limit: Annotated[int, Query(ge=1, le=100)] = 50, offset: Annotated[int, Query(ge=0)] = 0) -> list[AnalysisStatus]:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_analysis_service().list(project_id, limit=limit, offset=offset)
    except Exception as exc:
        _error(exc)


@router.get("/projects/{project_id}/published-results", response_model=list[NdtPublishedAnalysisResultResponse])
async def list_published_results(project_id: str, response: Response) -> list[NdtPublishedAnalysisResultResponse]:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_analysis_service().datasets.projects.list_published_results(project_id)
    except Exception as exc:
        _error(exc)


@router.post("/projects/{project_id}/published-results", response_model=NdtPublishedAnalysisResultResponse)
async def publish_analysis_result(
    project_id: str,
    body: NdtAnalysisPublishRequest,
    idempotency_key: IdempotencyKey,
    response: Response,
) -> NdtPublishedAnalysisResultResponse:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_analysis_service().publish(project_id, body, key=idempotency_key)
    except AnalysisAdmissionError as exc:
        _raise_admission_error(exc)
    except Exception as exc:
        _error(exc)


@router.get("/projects/{project_id}/analyses/{analysis_id}", response_model=AnalysisStatus)
async def get_analysis_status(project_id: str, analysis_id: str, response: Response) -> AnalysisStatus:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_analysis_service().status(project_id, analysis_id)
    except Exception as exc:
        _error(exc)


@router.post("/projects/{project_id}/analyses/{analysis_id}/cancel", response_model=AnalysisStatus)
async def cancel_analysis(project_id: str, analysis_id: str, body: AnalysisCancelRequest, idempotency_key: IdempotencyKey, response: Response) -> AnalysisStatus:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_analysis_service().cancel(project_id, analysis_id, body, key=idempotency_key)
    except Exception as exc:
        _error(exc)


@router.delete("/projects/{project_id}/analyses/{analysis_id}", status_code=204)
async def delete_analysis_result(
    project_id: str,
    analysis_id: str,
    expected_revision: Annotated[int, Query(ge=1)],
):
    try:
        await get_analysis_service().delete(project_id, analysis_id, expected_revision=expected_revision)
    except Exception as exc:
        _error(exc)


@router.post("/projects/{project_id}/analyses/{analysis_id}/retry", status_code=202, response_model=AnalysisStatus)
async def retry_analysis(project_id: str, analysis_id: str, body: AnalysisCancelRequest, idempotency_key: IdempotencyKey, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_analysis_service().retry(project_id, analysis_id, body, key=idempotency_key)
    except AnalysisAdmissionError as exc:
        _raise_admission_error(exc)
    except Exception as exc:
        _error(exc)


@router.get("/projects/{project_id}/analyses/{analysis_id}/result")
async def get_analysis_result(project_id: str, analysis_id: str, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_analysis_service().execution(project_id, analysis_id)
    except Exception as exc:
        _error(exc)


@router.get("/projects/{project_id}/analyses/{analysis_id}/result/raw")
async def download_analysis_result(project_id: str, analysis_id: str):
    try:
        result = await get_analysis_service().execution(project_id, analysis_id)
        if result["state"] != "succeeded":
            raise HTTPException(status_code=409, detail="此任务没有已接纳的厂商结果。")
        if result["vendor_json"]:
            content = result["vendor_json"].encode("utf-8")
            filename = "telegraphpole-result.json"
        elif result.get("iae_result"):
            content = json.dumps(result["iae_result"], ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
            filename = "iae-result.json"
        else:
            raise HTTPException(status_code=409, detail="此任务没有已接纳的厂商结果。")
        return Response(
            content=content,
            media_type="application/json",
            headers={"Cache-Control": "private, no-store", "Content-Disposition": f'attachment; filename="{filename}"', "X-Content-SHA256": hashlib.sha256(content).hexdigest(), "X-Content-Type-Options": "nosniff"},
        )
    except Exception as exc:
        _error(exc)


@router.get("/projects/{project_id}/analyses/{analysis_id}/result/images/{kind}")
async def get_analysis_image(project_id: str, analysis_id: str, kind: Literal["preview", "original"]):
    try:
        content, image = await get_analysis_service().image(project_id, analysis_id, kind)
        headers = {"Cache-Control": "private, no-store", "X-Content-SHA256": image["sha256"], "X-Content-Type-Options": "nosniff"}
        if kind == "original":
            headers["Content-Disposition"] = 'attachment; filename="iae-contour.bmp"'
        return Response(content=content, media_type=image["mime_type"], headers=headers)
    except Exception as exc:
        _error(exc)
