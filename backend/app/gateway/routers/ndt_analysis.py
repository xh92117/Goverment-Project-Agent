"""Authenticated capability discovery and fail-closed analysis admission."""

from typing import Annotated, NoReturn

from fastapi import APIRouter, HTTPException, Query, Response

from app.gateway.routers.ndt_datasets import _error, get_dataset_service
from app.gateway.routers.ndt_projects import IdempotencyKey
from app.ndt.analysis import AnalysisAdmissionError, AnalysisCancelRequest, AnalysisCapabilities, AnalysisService, AnalysisStatus, AnalysisSubmitRequest
from deerflow.runtime.user_context import get_effective_user_id

router = APIRouter(prefix="/api/ndt", tags=["ndt"])


def get_analysis_service() -> AnalysisService:
    return AnalysisService(get_dataset_service())


@router.get("/capabilities", response_model=AnalysisCapabilities)
async def get_capabilities(response: Response) -> AnalysisCapabilities:
    get_effective_user_id()
    response.headers["Cache-Control"] = "private, no-store"
    return AnalysisCapabilities()


@router.post("/projects/{project_id}/analyses", status_code=503, response_model=None, responses={409: {"description": "Input is not valid for analysis"}, 503: {"description": "No verified analysis software is available"}})
async def submit_analysis(project_id: str, body: AnalysisSubmitRequest, idempotency_key: IdempotencyKey) -> NoReturn:
    try:
        await get_analysis_service().submit(project_id, body, key=idempotency_key)
    except AnalysisAdmissionError as exc:
        raise HTTPException(status_code=503 if exc.code == "analysis_unavailable" else 409, detail={"code": exc.code, "blockers": exc.blockers}) from exc
    except Exception as exc:
        _error(exc)


@router.get("/projects/{project_id}/analyses", response_model=list[AnalysisStatus])
async def list_analyses(project_id: str, response: Response, limit: Annotated[int, Query(ge=1, le=100)] = 50, offset: Annotated[int, Query(ge=0)] = 0) -> list[AnalysisStatus]:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await get_analysis_service().list(project_id, limit=limit, offset=offset)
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
