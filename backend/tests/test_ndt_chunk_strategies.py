"""Synthetic boundary protection and parent-context retrieval acceptance."""
import pytest
from pydantic import ValidationError

from app.ndt.kb.chunking import heading, index_blocks, retrieval_children, structure_chunks
from app.ndt.kb.chunk_edits import preview_adjustment
from app.ndt.kb.library_schemas import ChunkAdjustment, LibraryReference, LibrarySearch, Permissions, PolicyPatch, RecipeParameters
from test_ndt_library import activate, build, library, request  # noqa: F401
from test_ndt_chunk_edits import save
from test_ndt_library_enhancements import embeddings, signing, publish  # noqa: F401


def chunks(text, **parameters):
    return structure_chunks({"pages": [{"page": None, "text": text}]}, RecipeParameters(**parameters))


def test_chapters_clauses_annexes_and_complete_paragraphs():
    text = "第一章 检测\n\n1.1 适用范围\n" + "同一完整段落。" * 40 + "\n\n1.1.1 限值\n10 mm\n\n附录 A 合成记录\n附录正文。"
    result = chunks(text, target_tokens=100)
    clause = next(block for block in result if block["clause_number"] == "1.1")
    assert clause["text"].endswith("同一完整段落。" * 40)
    assert clause["heading_path"] == ["第一章 检测", "1.1 适用范围"]
    child = next(block for block in result if block["clause_number"] == "1.1.1")
    assert child["parent"] == "1.1" and "10 mm" in child["text"]
    assert all(block["page"] is None for block in result)
    assert heading("10 mm") is None
    assert heading("10毫米") is None
    assert heading("1、适用范围")[2] == "1"
    assert heading("1.1适用范围")[2] == "1.1"
    assert result[-1]["title"] == "附录 A 合成记录"
    assert [b["anchor"] for b in result] == [b["anchor"] for b in chunks(text, target_tokens=100)]


@pytest.mark.parametrize("table", [
    "| 合成条件 |\n| --- |\n" + "| 单列记录仍须完整。 |\n" * 30,
    "| 限值 | 单位 |\n| --- | --- |\n" + "| 10 | mm |\n" * 30,
    "<table>\n<tr><th>限值</th><th>单位</th></tr>\n\n" + "<tr><td>10</td><td>mm</td></tr>\n" * 20 + "</table>",
])
def test_tables_keep_caption_units_rows_and_footnotes_in_both_strategies(table):
    protected = "表 1 合成限值\n\n单位：mm\n\n" + table.rstrip() + "\n\n注1：仅用于合成验收。"
    source = "# 2 限值\n\n一般说明。\n\n" + protected + "\n\n# 3 下一条款\n其他条件。"
    for strategy in ("structure", "parent_child"):
        parameters = RecipeParameters(chunk_strategy=strategy, target_tokens=100, parent_target_tokens=400)
        parents = chunks(source, **parameters.model_dump())
        tables = [b for b in index_blocks(parents, parameters.model_dump()) if b["unit_kind"] == "table"]
        assert len(tables) == (2 if strategy == "parent_child" else 1)
        assert all(b["text"] == protected and b["token_estimate"] > 100 for b in tables)


def test_children_preserve_exact_source_spans_sentences_and_code():
    text = "# 合成记录\n\n" + ("完整中文句子。English sentence ends here. " * 30)
    parents = chunks(text, chunk_strategy="parent_child", target_tokens=100, parent_target_tokens=800)
    parent = parents[0]
    children = retrieval_children(parent, 100)
    assert len(children) > 3
    for child in children:
        assert child["text"] == parent["text"][child["source_start"]:child["source_end"]]
        assert child["token_estimate"] <= 100
        assert child["parent_anchor"] == parent["anchor"]
    code = "```text\n1.2 not a clause\n" + "code sentence. " * 50 + "\n```"
    parents = chunks(code, chunk_strategy="parent_child", target_tokens=100, parent_target_tokens=400)
    assert len(parents) == 1 and retrieval_children(parents[0], 100)[0]["text"] == code
    clause = "4.1 " + "检测设备应保留完整条款上下文。" * 30
    parent = chunks(clause, chunk_strategy="parent_child", target_tokens=100)[0]
    assert parent["text"] == clause and len(retrieval_children(parent, 100)) > 1


def test_parent_parameter_validation_and_preview_invalidation(library):
    for values in ({"parent_target_tokens": 400, "target_tokens": 400}, {"parent_target_tokens": 8001}, {"overlap_tokens": 40}):
        with pytest.raises(ValidationError):
            RecipeParameters(chunk_strategy="parent_child", **values)
    with pytest.raises(ValidationError, match="结构分块"):
        request(library, method="graph", parameters={"chunk_strategy": "parent_child"})
    body = request(library, parameters={"chunk_strategy": "parent_child"})
    preview = library.preview(body)
    body.files[0].parameters.parent_target_tokens = 1600
    assert library.preview(body)["preview_id"] != preview["preview_id"]


def parent_request(library, **overrides):
    text = "# 合成背景\n\n" + "一般说明与适用背景。" * 150 + "唯一探伤标记需要记录。" + "后续检查说明。" * 25
    return request(library, text, parameters={"chunk_strategy": "parent_child", "target_tokens": 100, "parent_target_tokens": 1600}, **overrides)


def test_parent_context_candidate_grants_limits_and_revocation(library):
    generation = build(library, parent_request(library, permissions={"authorization_source": "test", "external_model": True, "snippet_chars": 180}))
    query = LibrarySearch(query="唯一探伤标记", strategy="keyword")
    assert library.search(query)["count"] == 0
    doc = library.documents(generation)[0]
    hits = library.structure(doc["document_id"], generation)["results"]
    assert len(hits) == doc["chunk_count"] == 1
    assert len(hits[0]["retrieval_children"]) == doc["retrieval_chunk_count"] > 10
    hit = library.search(query, generation=generation, testing=True)["results"][0]
    assert {key: value for key, value in hit["reference"].items() if key not in {"context_start", "context_end"}} == hits[0]["reference"]
    assert hits[0]["content"][hit["reference"]["context_start"]:hit["reference"]["context_end"]] == hit["content"]
    assert hit["route"].endswith("+parent_context") and hit["context_truncated"]
    assert "唯一探伤标记" in hit["content"] and len(hit["content"]) <= 180
    for value in (hit["reference"], hit["matched_child_reference"]):
        with pytest.raises(PermissionError):
            library.read(LibraryReference.model_validate(value))
    activate(library, generation)
    hit = library.search(query)["results"][0]
    assert library.search(LibrarySearch(query="一般说明", limit=10))["count"] == 1
    old_ref = LibraryReference.model_validate(hit["reference"])
    assert library.read(old_ref, purpose="external_model")["content"] == hit["content"]
    assert "唯一探伤标记" in library.read(old_ref)["content"]
    library.policy(doc["document_id"], PolicyPatch(permissions=Permissions(authorization_source="test", snippets=False, display=False), expected_version=1), "revoke-parent")
    assert library.search(query)["count"] == 0
    with pytest.raises(PermissionError):
        library.read(old_ref)


def test_editing_parent_regenerates_children_disable_and_old_evidence(library):
    generation = build(library, parent_request(library))
    doc = library.documents(generation)[0]
    activate(library, generation)
    old = library.search(LibrarySearch(query="唯一探伤标记"))["results"][0]
    body = ChunkAdjustment(generation=generation, revision=doc["revision"], expected_version=1, chunks=[{
        "anchor": old["reference"]["anchor"], "title": "合成背景", "text": "更新后校订结果。" * 70,
    }])
    updated, _, _ = save(library, doc, body)
    assert library.search(LibrarySearch(query="唯一探伤标记"), generation=updated, testing=True)["count"] == 0
    new_doc = library.documents(updated)[0]
    assert new_doc["retrieval_chunk_count"] > 1
    new_hit = library.search(LibrarySearch(query="校订结果"), generation=updated, testing=True)["results"][0]
    assert "manually_edited_chunk" in new_hit["warnings"]
    activate(library, updated, "activate-update")
    assert "唯一探伤标记" in library.read(LibraryReference.model_validate(old["reference"]))["content"]
    hits = library.structure(doc["document_id"], updated)["results"]
    disabled = ChunkAdjustment(generation=updated, revision=new_doc["revision"], expected_version=2, chunks=[{
        "anchor": hits[0]["reference"]["anchor"], "title": "合成背景", "text": hits[0]["content"], "enabled": False,
    }, {"title": "新增父块", "text": "新增补充说明。" * 60}])
    result, _, _ = save(library, new_doc, disabled, "disable-and-add")
    assert library.search(LibrarySearch(query="校订结果"), generation=result, testing=True)["count"] == 0
    assert library.search(LibrarySearch(query="新增补充"), generation=result, testing=True)["count"] == 1
    assert library.documents(result)[0]["enabled_chunk_count"] == 1
    disabled.rechunk = True
    disabled.target_tokens = 100
    with pytest.raises(ValidationError):
        preview_adjustment(library, doc["document_id"], disabled)


def test_semantic_index_embeds_children_and_returns_parent(library, embeddings):
    _, calls = embeddings
    body = parent_request(library)
    body.files[0].parameters.semantic_index = True
    generation = build(library, body)
    doc = library.documents(generation)[0]
    parent = library.structure(doc["document_id"], generation)["results"][0]
    assert len(calls) > 1 and all(len(text) < len(parent["content"]) for text in calls)
    import sqlite3
    with sqlite3.connect(library.store.directory(generation) / "retrieval.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM vectors").fetchone()[0] == doc["retrieval_chunk_count"]
    hit = library.search(LibrarySearch(query="唯一探伤标记", strategy="hybrid"), generation=generation, testing=True)["results"][0]
    assert hit["reference"] == parent["reference"] and hit["matched_child_reference"]


def test_long_clause_body_is_not_repeated_in_every_child_index(library, embeddings):
    _, calls = embeddings
    text = "4.1 " + "一般检测条件。" * 100 + "末尾唯一标记。"
    generation = build(library, request(library, text, parameters={"chunk_strategy": "parent_child", "target_tokens": 100, "semantic_index": True}))
    assert len(calls) > 1 and all(len(value) < len(text) for value in calls)
    assert sum("末尾唯一标记" in value for value in calls) == 1


def test_parent_child_signed_package_round_trip(library, signing, tmp_path, monkeypatch):
    from app.ndt.kb.library import LibraryService
    from app.ndt.kb.packages import PackageInstall, Packages
    from deerflow.config.paths import Paths
    source = LibraryService("admin", "public")
    generation = build(source, parent_request(source, permissions={"authorization_source": "test", "export": True}))
    activate(source, generation)
    package_id, data = publish(source, generation, "parent-package")
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: Paths(tmp_path / "deployment2"))
    target = LibraryService("admin", "public")
    manager = Packages(target)
    manager.stage(data)
    installed = manager.install(PackageInstall(package_id=package_id, expected_version=0), "install-parent")
    hit = target.search(LibrarySearch(query="唯一探伤标记"), generation=installed["generation"], testing=True)["results"][0]
    assert hit["route"].endswith("+parent_context") and hit["matched_child_reference"]
    assert target.store.state()["active"] is None
