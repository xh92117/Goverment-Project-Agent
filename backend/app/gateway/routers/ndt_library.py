"""Knowledge management authorization is separate from runtime evidence use."""
import errno
import json
import sqlite3
import zipfile
import zlib
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated

import anyio
from fastapi import APIRouter, BackgroundTasks, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import Field

from app.gateway.admin import require_admin_user
from app.gateway.routers.ndt_standards import _run
from app.ndt.kb.library import LibraryService
from app.ndt.kb.corpus_import import CHUNK_SIZE, MAX_DATABASE_BYTES
from app.ndt.kb.corpus_store import CorpusLibrary, CorpusPolicyPatch
from app.ndt.kb.library_schemas import BuildRequest, BuildStart, ChunkAdjustment, ChunkBuild, DocumentDeletion, DocumentPatch, LibraryReference, PolicyPatch, RecallRequest, Scope, TestSet
from app.ndt.kb.chunk_edits import preview_adjustment, start_adjustment
from app.ndt.kb.packages import PackageExport, PackageInstall, Packages
from app.ndt.kb.schemas import EvidenceRef, GenerationActivation, StandardImageKey, StandardsLookup, StrictModel
from deerflow.config.paths import get_paths
from deerflow.runtime.user_context import get_effective_user_id

router = APIRouter(prefix="/api/ndt/library", tags=["ndt-library"])
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]
CorpusDigest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
MAX_CORPUS_UPLOAD_BYTES = MAX_DATABASE_BYTES + CHUNK_SIZE


def _recall_model_readiness(hits, can_use_model):
    # Compare only documents this authenticated management search already returned.
    documents = {item["metadata"]["document_id"]: item for item in hits}
    return {"returned_documents": len(documents),
            "model_access_unavailable": sum(not can_use_model(item) for item in documents.values()),
            "standard_status_unverified": sum((item.get("current_status") or {}).get("status") == "unknown"
                                               for item in documents.values())}


async def service(request: Request, scope: Scope) -> LibraryService:
    if scope == "public":
        await require_admin_user(request, resource="公共知识库管理")
    return LibraryService(get_effective_user_id(), scope)


async def corpus_service(request: Request) -> CorpusLibrary:
    admin = await require_admin_user(request, resource="公共标准库更新", allow_auth_disabled=False)
    return CorpusLibrary(str(admin.id))


@router.get("/{scope}")
async def catalog(scope: Scope, request: Request, history_limit: int = Query(20, ge=1, le=100), history_offset: int = Query(0, ge=0)):
    return await _run((await service(request, scope)).catalog, history_limit=history_limit, history_offset=history_offset)


@router.post("/{scope}/uploads")
async def upload(scope: Scope, request: Request, file: UploadFile = File(...), authorization_source: str = Form(..., min_length=1, max_length=2000)):
    library = await service(request, scope)
    data = await file.read(25 * 1024 * 1024 + 1)
    return await _run(library.upload, file.filename or "document", data, authorization_source)


@router.post("/{scope}/preview")
async def preview(scope: Scope, body: BuildRequest, request: Request):
    return await _run((await service(request, scope)).preview, body)


@router.post("/{scope}/parses/recover")
async def recover_parses(scope: Scope, body: BuildRequest, request: Request):
    return await _run((await service(request, scope)).preview, body, recover_parses=True)


@router.post("/{scope}/builds")
async def build(scope: Scope, body: BuildStart, request: Request, background: BackgroundTasks, idempotency_key: Key):
    library = await service(request, scope)
    result = await _run(library.start, body, idempotency_key)
    background.add_task(library.run, result["id"])
    return result


@router.get("/{scope}/jobs/{job_id}")
async def job(scope: Scope, job_id: str, request: Request):
    return await _run((await service(request, scope)).job, job_id)


@router.post("/{scope}/jobs/{job_id}/retry")
async def retry(scope: Scope, job_id: str, request: Request, background: BackgroundTasks, idempotency_key: Key):
    library = await service(request, scope)
    result = await _run(library.retry, job_id, idempotency_key)
    background.add_task(library.run, result["id"])
    return result


@router.post("/{scope}/jobs/{job_id}/cancel")
async def cancel(scope: Scope, job_id: str, request: Request):
    return await _run((await service(request, scope)).cancel, job_id)


@router.post("/{scope}/activation")
async def activate(scope: Scope, body: GenerationActivation, request: Request, idempotency_key: Key):
    return await _run((await service(request, scope)).activate, body.generation, body.expected_version, idempotency_key)


@router.get("/{scope}/documents")
async def documents(scope: Scope, request: Request, generation: str | None = None):
    return await _run((await service(request, scope)).documents, generation)


@router.get("/{scope}/vector-status")
async def vector_status(scope: Scope, request: Request, generation: str | None = None):
    from app.ndt.kb.embedding_models import vector_status as status
    from app.ndt.kb.library_lock import library_reader
    return await _run(library_reader(status), await service(request, scope), generation)


@router.get("/{scope}/embedding-options")
async def embedding_options(scope: Scope, request: Request):
    from app.ndt.kb.embedding_models import options
    await service(request, scope)
    return await _run(options)


@router.get("/{scope}/documents/{document_id}/structure")
async def structure(scope: Scope, document_id: str, request: Request, generation: str | None = None):
    return await _run((await service(request, scope)).structure, document_id, generation)


@router.get("/{scope}/documents/{document_id}/graph")
async def graph(scope: Scope, document_id: str, request: Request, generation: str,
                offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=100)):
    from app.ndt.kb.graph import graph_view
    return await _run(graph_view, await service(request, scope), generation, document_id, offset, limit)


@router.post("/{scope}/template-grant")
async def template_grant(scope: Scope, body: LibraryReference, request: Request):
    library = await service(request, scope)
    def grant():
        if body.generation != library.store.state()["active"]:
            raise PermissionError("仅已启用模板可用于新草稿")
        evidence = library.read(body, require_grant=False)
        if not evidence["metadata"].get("contract"):
            raise ValueError("此文档不是模板契约")
        library.grant(body)
        return {"granted": True}
    return await _run(grant)


@router.post("/{scope}/documents/{document_id}/chunks/preview")
async def chunk_preview(scope: Scope, document_id: str, body: ChunkAdjustment, request: Request):
    return await _run(preview_adjustment, await service(request, scope), document_id, body)


@router.post("/{scope}/documents/{document_id}/chunks/builds")
async def chunk_build(scope: Scope, document_id: str, body: ChunkBuild, request: Request, background: BackgroundTasks, idempotency_key: Key):
    library = await service(request, scope)
    result = await _run(start_adjustment, library, document_id, body, idempotency_key)
    background.add_task(library.run, result["id"])
    return result


@router.patch("/{scope}/documents/{document_id}")
async def edit(scope: Scope, document_id: str, body: DocumentPatch, request: Request, idempotency_key: Key):
    return await _run((await service(request, scope)).edit_document, document_id, body, idempotency_key)


@router.delete("/{scope}/documents/{document_id}")
async def delete_document(scope: Scope, document_id: str, body: DocumentDeletion, request: Request, idempotency_key: Key):
    return await _run((await service(request, scope)).delete_document, document_id, body.expected_version, idempotency_key)


@router.patch("/{scope}/documents/{document_id}/policy")
async def policy(scope: Scope, document_id: str, body: PolicyPatch, request: Request, idempotency_key: Key):
    return await _run((await service(request, scope)).policy, document_id, body, idempotency_key)


@router.get("/public/standards-corpus")
async def standards_corpus(request: Request, sha256: Annotated[CorpusDigest | None, Query()] = None):
    return await _run((await corpus_service(request)).catalog, sha256)


@router.patch("/public/standards-corpus/{document_id}/policy")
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


@router.get("/public/standards-corpus/versions")
async def standards_corpus_versions(request: Request):
    from app.ndt.kb.corpus_versions import version_state

    return await _run(version_state, await corpus_service(request))


@router.post("/public/standards-corpus/stage")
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


@router.post("/public/standards-corpus/index")
async def standards_corpus_index(body: CorpusIndex, request: Request):
    from app.ndt.kb.corpus_ranking import build_corpus_vectors
    from app.ndt.kb.corpus_versions import version_state

    library = await corpus_service(request)
    state = await _run(version_state, library)
    return await _run(build_corpus_vectors, library, digest=body.candidate_digest,
                      base_digest=state["active_digest"], unpublished_only=True)


@router.post("/public/standards-corpus/diff")
async def standards_corpus_diff(body: CorpusDiff, request: Request):
    from app.ndt.kb.corpus_diff import diff_corpora
    from app.ndt.kb.corpus_versions import version_state

    library = await corpus_service(request)
    state = await _run(version_state, library)
    result = await _run(diff_corpora, library.root, body.base_digest or state["active_digest"], body.candidate_digest)
    return {**result, "expected_version": state["revision"]}


@router.post("/public/standards-corpus/accept")
async def standards_corpus_accept(body: CorpusAcceptance, request: Request, idempotency_key: Key):
    from app.ndt.kb.corpus_versions import accept_candidate

    return await _run(accept_candidate, await corpus_service(request), key=idempotency_key, **body.model_dump())


@router.post("/public/standards-corpus/activate")
async def standards_corpus_activate(body: CorpusSwitch, request: Request, idempotency_key: Key):
    from app.ndt.kb.corpus_versions import switch_version

    return await _run(switch_version, await corpus_service(request), key=idempotency_key, **body.model_dump())


@router.post("/public/standards-corpus/rollback")
async def standards_corpus_rollback(body: CorpusRollback, request: Request, idempotency_key: Key):
    from app.ndt.kb.corpus_versions import switch_version

    return await _run(switch_version, await corpus_service(request), key=idempotency_key, rollback=True, **body.model_dump())


@router.post("/public/standards-corpus/recall")
async def published_standards_recall(body: StandardsLookup, request: Request):
    library = await corpus_service(request)

    def search():
        diagnostics = {}
        generation, results = library.search(body, purpose="snippets", diagnostics=diagnostics)
        with library.store.connect(readonly=True) as db:
            readiness = _recall_model_readiness(results, lambda hit: library.corpus_access(
                hit["metadata"], "external_model", db=db, digest=hit["reference"]["revision"]) is not None)
        return generation, results, diagnostics, readiness

    generation, results, diagnostics, readiness = await _run(search)
    return {
        "count": len(results), "corpus_generation": generation, "warnings": diagnostics.get("warnings", []), "model_readiness": readiness,
        "results": [{
            "reference": hit["reference"], "source": "corpus", "title": hit["metadata"]["title"],
            "standard_number": hit["metadata"]["standard_number"], "edition": hit["metadata"]["edition"],
            "status": hit["current_status"]["status"], "locator": hit["location"]["clause_number"],
            "page": hit["location"]["page"], "snippet": hit["content"],
        } for hit in results],
    }


@router.post("/public/standards-corpus/recall/evidence")
async def published_standards_recall_evidence(body: LibraryReference, request: Request):
    result = await _run((await corpus_service(request)).read, body, purpose="display")
    return {"content": result["content"], "pagination": result["pagination"],
            "status": result["current_status"]["status"], "location": result["location"]}


@router.get("/{scope}/documents/{document_id}/original")
async def original(scope: Scope, document_id: str, request: Request, generation: str | None = None):
    library = await service(request, scope)
    def locate():
        docs = library.documents(generation)
        doc = next((doc for doc in docs if doc["document_id"] == document_id), None)
        if doc is None:
            raise KeyError(document_id)
        if not library._allowed(doc, "export"):
            raise PermissionError("原件下载未获授权")
        return library.root / "originals" / doc["source_sha256"] / ("source" + doc["extension"]), doc["filename"]
    path, filename = await _run(locate)
    return FileResponse(path, filename=filename)


@router.post("/{scope}/recall")
async def recall(scope: Scope, body: RecallRequest, request: Request):
    library = await service(request, scope)
    if body.joint:
        await require_admin_user(request, resource="公共与私人联合测试")
    result = await _run(library.search, body.search, generation=body.generation, testing=True)
    result["model_readiness"] = await _run(_recall_model_readiness, result["results"],
                                           lambda hit: library._allowed(hit["metadata"], "external_model"))
    if body.compare:
        comparison_search = body.search if body.comparison_generation else body.search.model_copy(update={"strategy": "keyword", "rerank": False})
        result["comparison"] = await _run(library.search, comparison_search, generation=body.comparison_generation or result["generation"], testing=True)
        result["comparison_note"] = "同题同策略候选对比，不切换活动库。" if body.comparison_generation else "同题关键词基线，不切换活动库。"
    if body.joint:
        other = LibraryService(library.owner, "private" if scope == "public" else "public")
        result["joint"] = await _run(other.search, body.search, testing=True)
    return result


@router.post("/{scope}/evidence")
async def management_evidence(scope: Scope, body: LibraryReference, request: Request):
    return await _run((await service(request, scope)).read, body, require_grant=False)


@router.post("/{scope}/standards-recall")
async def standards_recall(scope: Scope, body: StandardsLookup, request: Request):
    from app.ndt.kb.runtime import standard_search

    library = await service(request, scope)
    result = await _run(standard_search, library.owner, scope, body)
    hits = []
    for hit in result["results"]:
        reference, metadata = hit["reference"], hit["metadata"]
        location = hit.get("location", {})
        source = ("legacy" if reference["schema_version"] == "ndt-evidence-v1" else
                  "corpus" if metadata.get("source_kind") == "migrated_standard_corpus" else "library")
        # Retained standards intentionally omit the potentially sensitive clause heading.
        hits.append({"reference": reference, "source": source, "title": metadata.get("title") or metadata["standard_number"],
                     "standard_number": metadata["standard_number"], "edition": metadata["edition"],
                     "status": hit["current_status"]["status"], "locator": location.get("clause_number") or metadata.get("number"),
                     "page": location.get("page") or next(iter(metadata.get("pages") or ()), None)})
    # The business lookup uses model permission. Expose the ranking and locations
    # here; the separate reader checks display permission before returning text.
    return {key: result[key] for key in ("count", "elapsed_ms", "warnings", "generation", "legacy_generation",
                                         "corpus_generation", "corpus_retrieval", "statuses") if key in result} | {"results": hits}


@router.post("/{scope}/standards-recall/evidence")
async def standards_recall_evidence(scope: Scope, body: EvidenceRef | LibraryReference, request: Request):
    from app.ndt.kb.runtime import read_standard_evidence

    library = await service(request, scope)
    if body.scope != scope:
        raise HTTPException(403, "证据范围与标准检索范围不匹配")
    result = await _run(read_standard_evidence, library.owner, body, purpose="display")
    return {"content": result["content"], "pagination": result.get("pagination"),
            "status": result["current_status"]["status"]}


@router.post("/evidence/read")
async def runtime_evidence(body: LibraryReference):
    return await _run(LibraryService(get_effective_user_id(), body.scope).read, body)


class StandardImageRead(StrictModel):
    reference: LibraryReference
    image_key: StandardImageKey


@router.post("/evidence/standard-image")
async def standard_image(body: StandardImageRead):
    from app.ndt.kb.runtime import read_standard_image

    content, _ = await _run(read_standard_image, get_effective_user_id(), body.reference, body.image_key)
    return Response(content, media_type="image/jpeg", headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/{scope}/page-image")
async def management_page(scope: Scope, body: LibraryReference, request: Request):
    from app.ndt.kb.visual import page_image
    return await _run(page_image, await service(request, scope), body, require_grant=False)


@router.post("/evidence/page")
async def evidence_page(body: LibraryReference):
    from app.ndt.kb.visual import page_image
    return await _run(page_image, LibraryService(get_effective_user_id(), body.scope), body)


@router.post("/public/packages/export")
async def export_package(body: PackageExport, request: Request, idempotency_key: Key):
    return await _run(Packages(await service(request, "public")).export, body, idempotency_key)


@router.get("/public/packages/{package_id}/download")
async def download_package(package_id: str, request: Request):
    packages = Packages(await service(request, "public"))
    def locate():
        record = packages.record(package_id)
        for item in record["manifest"]["documents"]:
            doc = json.loads(packages.object(item["content"]))["document"]
            if not packages.library._allowed(doc, "export"):
                raise PermissionError("资料分发许可已撤销")
        path = packages.root / (package_id + ".zip")
        if not path.is_file():
            raise FileNotFoundError("此包未在本部署准备下载文件")
        return path
    return FileResponse(await _run(locate), filename="knowledge-" + package_id[:12] + ".zip")


@router.post("/public/packages/stage")
async def stage_package(request: Request, file: UploadFile = File(...)):
    packages = Packages(await service(request, "public"))
    return await _run(packages.stage, await file.read(100_000_001))


@router.get("/public/packages/{package_id}")
async def preview_package(package_id: str, request: Request):
    return await _run(Packages(await service(request, "public")).preview, package_id)


@router.post("/public/packages/install")
async def install_package(body: PackageInstall, request: Request, idempotency_key: Key):
    return await _run(Packages(await service(request, "public")).install, body, idempotency_key)


@router.post("/{scope}/test-sets")
async def save_tests(scope: Scope, body: TestSet, request: Request):
    return await _run((await service(request, scope)).save_tests, body)


@router.post("/{scope}/test-sets/{test_id}/run")
async def evaluate(scope: Scope, test_id: str, request: Request, generation: str | None = None, comparison_generation: str | None = None):
    library = await service(request, scope)
    result = await _run(library.evaluate, test_id, generation)
    if comparison_generation:
        result["comparison"] = await _run(library.evaluate, test_id, comparison_generation)
    return result


class MigrationFile(StrictModel):
    legacy_path: str = Field(min_length=1, max_length=1000)
    authorization_source: str = Field(min_length=1, max_length=2000)


@router.get("/{scope}/migration")
async def migration(scope: Scope, request: Request):
    return await _run((await service(request, scope)).migration_preview)


@router.post("/{scope}/migration")
async def migrate(scope: Scope, body: MigrationFile, request: Request):
    return await _run((await service(request, scope)).migrate_file, body.legacy_path, body.authorization_source)
