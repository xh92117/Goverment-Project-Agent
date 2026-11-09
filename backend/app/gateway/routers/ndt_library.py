"""Administrator release controls for the public standards corpus."""

import errno
import sqlite3
import zipfile
import zlib
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated

import anyio
from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import Field

from app.gateway.admin import require_admin_user
from app.gateway.routers.ndt_standards import _run
from app.ndt.kb.corpus_import import CHUNK_SIZE, MAX_DATABASE_BYTES
from app.ndt.kb.corpus_store import CorpusLibrary, CorpusPolicyPatch
from app.ndt.kb.schemas import LibraryReference, StandardsLookup, StrictModel
from deerflow.config.paths import get_paths

router = APIRouter(prefix="/api/ndt/library/public", tags=["ndt-standards-corpus"])
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200, pattern=r"\S")]
CorpusDigest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
MAX_CORPUS_UPLOAD_BYTES = MAX_DATABASE_BYTES + CHUNK_SIZE


async def corpus_service(request: Request) -> CorpusLibrary:
    admin = await require_admin_user(request, resource="公共标准库管理", allow_auth_disabled=False)
    return CorpusLibrary(str(admin.id))


@router.get("/standards-corpus")
async def standards_corpus(request: Request, sha256: Annotated[CorpusDigest | None, Query()] = None):
    return await _run((await corpus_service(request)).catalog, sha256)


@router.patch("/standards-corpus/{document_id}/policy")
async def standards_corpus_policy(
    document_id: str, body: CorpusPolicyPatch, request: Request, idempotency_key: Key,
    sha256: Annotated[CorpusDigest | None, Query()] = None,
):
    return await _run((await corpus_service(request)).policy, document_id, body, idempotency_key, corpus_digest=sha256)


class CorpusDiff(StrictModel):
    candidate_digest: CorpusDigest
    base_digest: CorpusDigest | None = None


class CorpusSwitch(StrictModel):
    candidate_digest: CorpusDigest
    expected_version: int = Field(ge=0)


class CorpusAcceptance(CorpusSwitch):
    preview_sha256: CorpusDigest
    keyword_only: bool = False


class CorpusRollback(StrictModel):
    candidate_digest: CorpusDigest | None
    expected_version: int = Field(ge=0)


class CorpusIndex(StrictModel):
    candidate_digest: CorpusDigest


@router.get("/standards-corpus/versions")
async def standards_corpus_versions(request: Request):
    from app.ndt.kb.corpus_versions import version_state

    return await _run(version_state, await corpus_service(request))


@router.post("/standards-corpus/stage")
async def standards_corpus_stage(request: Request, sha256: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")]):
    """Verify a complete migration ZIP and register it as a candidate."""
    from app.ndt.kb.corpus_import import stage_package

    await corpus_service(request)
    if (request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/zip"
            or request.headers.get("content-encoding", "identity").lower() != "identity"):
        raise HTTPException(415, "请上传一个标准迁移 ZIP 文件。")
    if length := request.headers.get("content-length"):
        if not length.isascii() or not length.isdecimal() or len(length) > 20:
            raise HTTPException(400, "无效的文件长度。")
        if int(length) > MAX_CORPUS_UPLOAD_BYTES:
            raise HTTPException(413, "标准迁移包超过上传大小限制。")
    try:
        temporary = TemporaryDirectory(prefix="ndt-standard-upload-")
        package = Path(temporary.name) / "standards.zip"
        try:
            size = 0
            async with await anyio.open_file(package, "xb") as target:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_CORPUS_UPLOAD_BYTES:
                        raise HTTPException(413, "标准迁移包超过上传大小限制。")
                    await target.write(chunk)
            if not size:
                raise HTTPException(422, "标准迁移包为空。")
        except BaseException:
            temporary.cleanup()
            raise

        def stage():
            # The worker owns the file until verification settles, even on client cancellation.
            with temporary:
                try:
                    return stage_package(package, get_paths().base_dir, sha256)
                except KeyError as error:
                    raise ValueError("标准迁移包缺少必要的记录。") from error

        return await _run(stage)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, sqlite3.DatabaseError, zlib.error) as error:
        raise HTTPException(422, "标准迁移包损坏或格式不受支持。") from error
    except OSError as error:
        code = 507 if error.errno in {errno.ENOSPC, errno.EDQUOT} else 503
        raise HTTPException(code, "标准库暂存空间不可用。") from error


@router.post("/standards-corpus/index")
async def standards_corpus_index(body: CorpusIndex, request: Request):
    from app.ndt.kb.corpus_ranking import build_corpus_vectors
    from app.ndt.kb.corpus_versions import version_state

    library = await corpus_service(request)
    state = await _run(version_state, library)
    return await _run(build_corpus_vectors, library, digest=body.candidate_digest,
                      base_digest=state["active_digest"], unpublished_only=True)


@router.post("/standards-corpus/diff")
async def standards_corpus_diff(body: CorpusDiff, request: Request):
    from app.ndt.kb.corpus_diff import diff_corpora
    from app.ndt.kb.corpus_versions import version_state

    library = await corpus_service(request)
    state = await _run(version_state, library)
    result = await _run(diff_corpora, library.root, body.base_digest or state["active_digest"], body.candidate_digest)
    return {**result, "expected_version": state["revision"]}


@router.post("/standards-corpus/accept")
async def standards_corpus_accept(body: CorpusAcceptance, request: Request, idempotency_key: Key):
    from app.ndt.kb.corpus_versions import accept_candidate

    return await _run(accept_candidate, await corpus_service(request), key=idempotency_key, **body.model_dump())


@router.post("/standards-corpus/activate")
async def standards_corpus_activate(body: CorpusSwitch, request: Request, idempotency_key: Key):
    from app.ndt.kb.corpus_versions import switch_version

    return await _run(switch_version, await corpus_service(request), key=idempotency_key, **body.model_dump())


@router.post("/standards-corpus/rollback")
async def standards_corpus_rollback(body: CorpusRollback, request: Request, idempotency_key: Key):
    from app.ndt.kb.corpus_versions import switch_version

    return await _run(switch_version, await corpus_service(request), key=idempotency_key, rollback=True, **body.model_dump())


@router.post("/standards-recall")
async def standards_recall(body: StandardsLookup, request: Request):
    library = await corpus_service(request)
    diagnostics = {}
    generation, results = await _run(library.search, body, purpose="snippets", diagnostics=diagnostics)
    return {
        "count": len(results), "corpus_generation": generation, "warnings": diagnostics.get("warnings", []),
        "results": [{
            "reference": hit["reference"], "source": "corpus", "title": hit["metadata"]["title"],
            "standard_number": hit["metadata"]["standard_number"], "edition": hit["metadata"]["edition"],
            "status": hit["current_status"]["status"], "locator": hit["location"]["clause_number"],
            "page": hit["location"]["page"], "snippet": hit["content"],
        } for hit in results],
    }


@router.post("/standards-recall/evidence")
async def standards_recall_evidence(body: LibraryReference, request: Request):
    result = await _run((await corpus_service(request)).read, body, purpose="display")
    return {"content": result["content"], "pagination": result["pagination"],
            "status": result["current_status"]["status"], "location": result["location"]}
