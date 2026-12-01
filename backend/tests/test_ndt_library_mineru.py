"""Synthetic PDFs only: exercise the real adapter/cache without provider traffic."""
from unittest.mock import Mock

import fitz
import pytest

from app.ndt.kb.library import LibraryService
from app.ndt.kb.library_schemas import BuildRequest, BuildStart, LibraryReference, LibrarySearch, Permissions, PolicyPatch
from deerflow.knowledge import extractors
from deerflow.knowledge.generations import GenerationConflict
from test_ndt_library import activate, build, library  # noqa: F401


@pytest.fixture
def mineru(monkeypatch):
    monkeypatch.setenv("MINERU_API_TOKEN", "synthetic-never-sent")
    parser = Mock(return_value="# 1 检测\n\nMINERU OUTPUT 合成检测。\n\n## 1.1 限值\n\n|限值|单位|\n|---|---|\n|10|mm|")
    monkeypatch.setattr(extractors, "_parse_pdf_with_mineru", parser)
    return parser


def pdf_bytes():
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 80), "Native text must not become the default chunks.")
        return pdf.tobytes()


def selection(library, data=None, **overrides):
    uploaded = library.upload("synthetic.pdf", data or pdf_bytes(), "synthetic only")
    assert uploaded["error"] is None
    return BuildRequest(files=[{"upload_id": uploaded["upload_id"], "title": "合成 PDF",
                              "permissions": {"authorization_source": "synthetic", "external_parser": True}, **overrides}])


def test_pdf_permission_markdown_cache_candidate_and_old_reference(library, mineru, monkeypatch):
    body = selection(library)
    mineru.assert_not_called()
    body.files[0].permissions.external_parser = False
    with pytest.raises(PermissionError, match="MinerU"):
        library.preview(body)
    mineru.assert_not_called()
    body.files[0].permissions.external_parser = True
    first = library.preview(body)
    repeated = library.preview(body)
    assert first["preview_id"] == repeated["preview_id"]
    assert first["parser_requests"] == 1 and repeated["parser_requests"] == 0
    assert first["model_calls"] is None and first["cost"] is None
    assert first["files"][0]["parser"] == "pdf:mineru"
    assert all(block["page"] is None for block in first["files"][0]["blocks"])
    markdown = next((library.root / "parses").rglob("*.mineru.md"))
    assert "MINERU OUTPUT" in markdown.read_text(encoding="utf-8")
    generation = build(library, body)
    mineru.assert_called_once()
    assert library.store.state()["active"] is None
    assert library.search(LibrarySearch(query="MINERU"))["count"] == 0
    activate(library, generation)
    hit = library.search(LibrarySearch(query="MINERU"))["results"][0]
    assert "Native text" not in hit["content"]
    ref = LibraryReference.model_validate(hit["reference"])
    original = library.read(ref)["content"]
    monkeypatch.setenv("MINERU_LANGUAGE", "en")
    with pytest.raises(GenerationConflict, match="预览"):
        library.start(BuildStart(preview_id=first["preview_id"], request=body), "stale")
    updated = build(library, body, "new-config")
    assert mineru.call_count == 2
    activate(library, updated, "activate-new")
    assert library.read(ref)["content"] == original
    assert library.documents()[0]["parse_revision"] != first["files"][0]["parse_revision"]


def test_mineru_cache_is_scoped_and_revocation_applies(library, mineru):
    data = pdf_bytes()
    body = selection(library, data)
    generation = build(library, body)
    activate(library, generation)
    other = LibraryService("owner-b", "private")
    other.preview(selection(other, data))
    public = LibraryService("admin", "public")
    public.preview(selection(public, data))
    assert mineru.call_count == 3
    with pytest.raises(KeyError):
        other.preview(body)
    document = library.documents()[0]
    library.policy(document["document_id"], PolicyPatch(
        permissions=Permissions(authorization_source="revoked", external_parser=False),
        expected_version=library.store.state()["revision"]), "revoke-parser")
    with pytest.raises(PermissionError, match="未许可"):
        library.preview(body)
    assert mineru.call_count == 3


def test_standard_license_controls_remote_parse(library, mineru):
    body = selection(library, document_type="standard", standard={
        "standard_number": "SYNTHETIC-1", "edition": "2026", "title": "Synthetic", "source": "synthetic",
        "method": "impact_echo",
        "license": {"authorization_source": "synthetic", "store_full_text": True},
    })
    with pytest.raises(PermissionError):
        library.preview(body)
    mineru.assert_not_called()
    body.files[0].standard.license.external_parser = True
    assert library.preview(body)["files"][0]["parser"] == "pdf:mineru"


def test_missing_configuration_and_unknown_failure_do_not_replay(library, mineru, monkeypatch):
    body = selection(library)
    monkeypatch.delenv("MINERU_API_TOKEN")
    with pytest.raises(ValueError, match="尚未配置"):
        library.preview(body)
    mineru.assert_not_called()
    monkeypatch.setenv("MINERU_API_TOKEN", "synthetic")
    mineru.side_effect = RuntimeError("secret signed URL must not leak")
    with pytest.raises(ValueError, match="待核验") as error:
        library.preview(body)
    assert "secret" not in str(error.value)
    with pytest.raises(ValueError, match="待核验"):
        library.preview(body)
    mineru.assert_called_once()
    assert library.store.state()["active"] is None


def test_confirmed_failure_can_retry_and_cache_tampering_blocks(library, mineru):
    body = selection(library)
    mineru.side_effect = [extractors.MinerUParseFailed("failed"), "# 1 检测\n合成重试结果"]
    with pytest.raises(ValueError, match="已确认解析失败"):
        library.preview(body)
    library.preview(body)
    assert mineru.call_count == 2
    next((library.root / "parses").rglob("*.mineru.md")).write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="缓存校验失败"):
        library.preview(body)
    assert mineru.call_count == 2


def test_bom_markdown_and_inflight_receipt(library, mineru):
    body = selection(library)
    def parse_once(path, **kwargs):
        with pytest.raises(ValueError, match="正在进行"):
            library.preview(body)
        return "\ufeff# 1 检测\r\n\r\n合成 UTF-8 BOM 正文"
    mineru.side_effect = parse_once
    first = library.preview(body)
    assert library.preview(body)["preview_id"] == first["preview_id"]
    mineru.assert_called_once()


def test_strict_extractor_rejects_fallback_cache_without_changing_legacy(tmp_path, mineru, monkeypatch):
    path = tmp_path / "synthetic.pdf"
    path.write_bytes(pdf_bytes())
    local = Mock(return_value="# Local fallback")
    monkeypatch.setattr(extractors, "_parse_pdf_with_pymupdf4llm", local)
    mineru.side_effect = RuntimeError("synthetic provider failure")
    assert extractors.extract_pdf_text_with_metadata(path).parser == "pdf:pymupdf4llm"
    with pytest.raises(RuntimeError, match="synthetic provider"):
        extractors.extract_pdf_text_with_metadata(path, strict_mineru=True)
    local.assert_called_once()
    mineru.side_effect = None
    assert extractors.extract_pdf_text_with_metadata(path, strict_mineru=True).parser == "pdf:mineru"
    assert extractors.extract_pdf_text_with_metadata(path, strict_mineru=True).cache_hit
