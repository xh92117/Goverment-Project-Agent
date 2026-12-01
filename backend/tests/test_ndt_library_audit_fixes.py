"""Offline regressions for the seven knowledge-library audit findings."""
import json
import sqlite3

import pytest

from app.ndt.kb.chunk_edits import preview_adjustment, start_adjustment
from app.ndt.kb.enhancements import index_text
from app.ndt.kb.graph import clause_span
from app.ndt.kb.library import LibraryService
from app.ndt.kb.library_schemas import (
    BuildStart, ChunkAdjustment, ChunkBuild, LibraryReference, LibrarySearch,
    Permissions, PolicyPatch, RetrievalSettings,
)
from app.ndt.kb.packages import PackageInstall, Packages
from app.ndt.kb.templates import load_template
from deerflow.config.paths import Paths
from deerflow.knowledge.generations import GenerationConflict
from test_ndt_library import activate, build, library, request  # noqa: F401
from test_ndt_library_enhancements import embeddings, publish, signing  # noqa: F401
from test_ndt_library_workflow import graph_model  # noqa: F401


def standard(**license_overrides):
    return {"standard_number": "SYNTHETIC-IE", "edition": "2025", "title": "合成标准", "source": "test", "method": "impact_echo",
            "status": "current", "status_source": "test", "status_checked_on": "2026-10-22",
            "license": {"store_full_text": True, "display": True, "snippets": True, "external_model": True,
                        "authorization_source": "test", **license_overrides}}


@pytest.mark.parametrize("purpose", ["snippets", "external_model"])
@pytest.mark.parametrize("method", ["chunks", "wiki"])
def test_excerpt_cannot_leak_long_heading_or_template_metadata(library, purpose, method):
    sentinel = "仅完整原文许可才能读取的尾部"
    text = "4.1 检测" + "长标题也是正文。" * 130 + sentinel
    body = request(library, text, method=method,
                   document_type="report_template" if method == "wiki" else "reference", confirmed=True,
                   permissions={"authorization_source": "test", "external_model": True, "snippet_chars": 8})
    generation = build(library, body)
    activate(library, generation)
    hit = library.search(LibrarySearch(query="检测"), purpose=purpose)["results"][0]
    ref = LibraryReference.model_validate(hit["reference"])
    for evidence in (hit, library.read(ref, purpose=purpose)):
        assert len(evidence["content"]) <= 8
        assert sentinel not in json.dumps(evidence, ensure_ascii=False)
        assert len(evidence["location"]["title"]) <= 8
        assert evidence["metadata"]["number"] == "4.1"
    assert sentinel in library.read(ref, purpose="display")["content"]
    assert sentinel in library.structure(ref.document_id)["results"][0]["location"]["title"]
    if method == "wiki":
        assert load_template(library.owner, ref, "report")["contract"]["sections"] == [text]
        assert load_template(library.owner, ref, "report", purpose=purpose)["contract"]["excerpt_only"]


def test_visual_excerpt_keeps_coordinates_without_hidden_region_or_table_text(library):
    import fitz
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((50, 70), "1 Inspection source with text beyond the permitted excerpt.")
    for y in (100, 130, 160):
        page.draw_line((50, y), (250, y))
    for x in (50, 150, 250):
        page.draw_line((x, 100), (x, 160))
    for x, y, value in [(60, 120, "Limit"), (160, 120, "Unit"), (60, 150, "SECRET99"), (160, 150, "mm")]:
        page.insert_text((x, y), value)
    upload = library.upload("table.pdf", pdf.tobytes(), "synthetic")
    body = request(library)
    body.files[0].upload_id = upload["upload_id"]
    body.files[0].method = "visual"
    body.files[0].permissions.snippet_chars = 8
    generation = build(library, body)
    full = library.structure(library.documents(generation)[0]["document_id"], generation)["results"]
    assert any(hit["location"]["visual"]["tables"] for hit in full)
    for hit in full:
        restricted = library.read(LibraryReference.model_validate(hit["reference"]), purpose="external_model", require_grant=False)
        assert "SECRET99" not in json.dumps(restricted, ensure_ascii=False)
        assert all("text" not in region for region in restricted["location"]["visual"]["regions"])
        assert all(set(table) == {"bbox"} for table in restricted["location"]["visual"]["tables"])


def test_standard_graph_uses_build_method_and_exact_original_clause(library, graph_model):
    text = "前言及背景材料。" * 260 + "\n\n# 5.2 检测\n超声法用于缺陷检测。\n\n# 5.3 其他\n冲击法用于裂纹检测。"
    body = request(library, text, method="graph", document_type="standard", standard=standard(snippet_chars=90),
                   parameters={"graph_extraction": "model"})
    generation = build(library, body)
    activate(library, generation)
    hit = library.search(LibrarySearch(query="超声法", strategy="graph"))["results"][0]
    assert hit["metadata"]["method"] == "graph"
    assert hit["metadata"]["standard"]["method"] == "impact_echo"
    assert "超声法用于缺陷检测。" in hit["content"] and hit["context_start"] > 2000
    # A conflicting query must never move an exact-clause result to the next clause.
    hit = library.search(LibrarySearch(query="冲击法", standard_number="SYNTHETIC-IE", clause_number="５．２"))["results"][0]
    assert "超声法用于缺陷检测。" in hit["content"] and "冲击法" not in hit["content"]
    assert text[hit["context_start"]:hit["context_start"] + len(hit["content"])] == hit["content"]
    assert hit["metadata"]["number"] == "５．２"
    assert not library.search(LibrarySearch(query="检测", standard_number="SYNTHETIC-IE", clause_number="5.20"))["count"]
    assert len(graph_model) > 0


def test_clause_locator_excludes_tables_code_and_retains_subclauses():
    fake = "```text\n5.2 代码中的假条款\n```\n\n| 5.2 表格中的假条款 |\n| --- |\n| 限值 |\n\n"
    assert clause_span(fake + "5.2 mm", "5.2") is None
    clause = "# 5.2 检测\n正文。\n\n# 5.2.1 子条款\n条件。\n\n"
    text = fake + clause + "# 5.20 另一个条款\n不应混入。"
    start, end = clause_span(text, "５．２")
    assert text[start:end] == clause


@pytest.mark.parametrize("wiki", [False, True])
def test_build_receipt_replays_before_preview_even_after_activation(library, monkeypatch, wiki):
    body = request(library, "# 检测报告\n{{项目名称}}", method="wiki" if wiki else "chunks",
                   document_type="report_template" if wiki else "reference", confirmed=True,
                   fields=[{"name": "项目名称"}] if wiki else [])
    preview = library.preview(body.model_copy(deep=True))
    start = BuildStart(preview_id=preview["preview_id"], request=body)
    original = start.model_dump_json()
    job = library.start(start, "receipt")
    assert start.model_dump_json() == original
    library.run(job["id"])
    activate(library, library.job(job["id"])["result"]["generation"])
    def unexpected_preview(*args, **kwargs):
        pytest.fail("A replay must not parse or make model calls again")
    monkeypatch.setattr(library, "preview", unexpected_preview)
    assert library.start(BuildStart.model_validate_json(original), "receipt") == library.job(job["id"])
    changed = start.model_copy(deep=True)
    changed.request.files[0].title = "另一个请求"
    with pytest.raises(GenerationConflict, match="幂等键"):
        library.start(changed, "receipt")


def test_live_standard_status_matches_catalog_search_and_survives_rollback(library):
    generation = build(library, request(library, document_type="standard", standard=standard()))
    activate(library, generation)
    document = library.documents()[0]
    library.policy(document["document_id"], PolicyPatch(
        permissions=Permissions.model_validate(document["permissions"]), expected_version=1,
        status={"status": "withdrawn", "status_source": "synthetic withdrawal", "status_checked_on": "2026-10-22"}), "withdraw")
    activate(library, generation, "rollback")
    catalog = library.catalog()
    for doc in [library.documents(generation)[0], catalog["documents"][0], catalog["inventory"][0]]:
        assert doc["standard"]["status"] == "withdrawn"
        assert doc["standard"]["status_source"] == "synthetic withdrawal"
    assert library.search(LibrarySearch(query="检测"))["count"] == 0
    hit = library.search(LibrarySearch(query="检测", statuses=["withdrawn"]))["results"][0]
    assert hit["metadata"]["standard"]["status"] == hit["current_status"]["status"] == "withdrawn"
    _, entries = library.store.entries(generation)
    assert entries[0].metadata["library"]["standard"]["status"] == "current"


@pytest.mark.parametrize("populated", [False, True])
def test_package_install_preserves_receivers_retrieval_settings(library, signing, tmp_path, monkeypatch, populated):
    source = LibraryService("admin", "public")
    body = request(source, permissions={"authorization_source": "test", "export": True})
    body.retrieval = RetrievalSettings(strategy="graph", limit=4)
    source_generation = build(source, body)
    package_id, data = publish(source, source_generation, "package")
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: Paths(tmp_path / "receiver"))
    target = LibraryService("admin", "public")
    settings = RetrievalSettings()
    if populated:
        local = request(target, "# 接收端\n已有本地资料。")
        local.retrieval = settings = RetrievalSettings(strategy="keyword", limit=2, graph_depth=0, max_model_calls=0)
        activate(target, build(target, local))
    manager = Packages(target)
    preview = manager.stage(data)
    previous = target.store.state()["active"]
    result = manager.install(PackageInstall(package_id=package_id, expected_version=preview["expected_version"]), "install")
    assert target.store.state()["active"] == previous
    assert target.retrieval_settings(result["generation"]) == settings
    target.store.verify(result["generation"])
    activate(target, result["generation"], "package-activate")
    assert target.search(LibrarySearch(query="检测"))["strategy"] == settings.strategy
    assert target.catalog()["retrieval"] == settings.model_dump()


@pytest.mark.parametrize("strategy", ["structure", "parent_child"])
def test_vector_package_skips_disabled_and_parent_blocks_and_preserves_index_text(library, embeddings, signing, tmp_path, monkeypatch, strategy):
    _, calls = embeddings
    source = LibraryService("admin", "public")
    text = "# 1 总则\n\n## 1.1 " + "超声检测完整条款正文。" * 30 + "\n\n## 1.2 停用检测\n不应召回。"
    body = request(source, text, permissions={"authorization_source": "test", "export": True},
                   parameters={"semantic_index": True, "chunk_strategy": strategy, "target_tokens": 100, "parent_target_tokens": 800})
    generation = build(source, body)
    doc = source.documents(generation)[0]
    hits = source.structure(doc["document_id"], generation)["results"]
    adjustment = ChunkAdjustment(generation=generation, revision=doc["revision"], expected_version=0, chunks=[
        {"anchor": hit["reference"]["anchor"], "title": hit["location"]["title"], "text": hit["content"],
         "enabled": "停用" not in hit["location"]["title"]} for hit in hits])
    preview = preview_adjustment(source, doc["document_id"], adjustment)
    job = start_adjustment(source, doc["document_id"], ChunkBuild(preview_id=preview["preview_id"], request=adjustment), "disable")
    source.run(job["id"])
    assert source.job(job["id"])["state"] == "testable"
    generation = source.job(job["id"])["result"]["generation"]
    package_id, data = publish(source, generation, "package")
    before_calls = len(calls)
    _, original_entries = source.store.entries(generation)
    original_text = {e.index_id: index_text(e, source.store.directory(generation)) for e in original_entries if e.entry_type == "section"}
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: Paths(tmp_path / "receiver"))
    target = LibraryService("admin", "public")
    manager = Packages(target)
    manager.stage(data)
    result = manager.install(PackageInstall(package_id=package_id, expected_version=0), "install")
    assert result["status"] == "ready" and len(calls) == before_calls
    _, entries = target.store.entries(result["generation"])
    sections = [e for e in entries if e.entry_type == "section"]
    assert {e.index_id: index_text(e, target.store.directory(result["generation"])) for e in sections} == original_text
    with sqlite3.connect(target.store.directory(result["generation"]) / "retrieval.sqlite3") as db:
        vector_ids = {row[0] for row in db.execute("SELECT id FROM vectors")}
    assert vector_ids == {e.index_id for e in sections if e.metadata["block"].get("enabled", True) and e.metadata["block"].get("chunk_role") != "parent"}
    assert any(not e.metadata["block"].get("enabled", True) for e in sections)
    result = target.search(LibrarySearch(query="超声", strategy="keyword"), generation=result["generation"], testing=True)
    assert result["count"] and "超声" in result["results"][0]["content"]
