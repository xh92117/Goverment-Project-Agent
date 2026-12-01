"""Recall regressions: shared filenames, Chinese short words and bounded selection."""
from pathlib import Path

import pytest

from deerflow.knowledge import sqlite_index
from deerflow.knowledge.schemas import KnowledgeIndexEntry, KnowledgeIndexSearchRequest
from app.ndt.kb.library_schemas import LibrarySearch
from test_ndt_library import activate, build, library, request  # noqa: F401


def test_library_exact_source_beats_shared_document_title(library):
    phrase = "桥梁拉索振动监测采用双端同步采集并计算传播时间"
    body = "# 原理\n" + phrase + "。\n\n" + "\n\n".join(
        f"# 附录{i}\n仪器保存条件与产品包装说明。" for i in range(8))
    recipe = request(library, body)
    recipe.files[0].title = "桥梁拉索振动监测采用双端同步采集设备手册"
    activate(library, build(library, recipe))
    result = library.search(LibrarySearch(query=phrase, strategy="keyword", max_model_calls=0))
    assert phrase in result["results"][0]["content"]
    assert result["model_calls"] == 0


def index(tmp_path: Path, bodies: list[tuple[str, str, str]]):
    entries = []
    for key, title, content in bodies:
        path = f"{key}.md"
        (tmp_path / path).write_text(content, encoding="utf-8")
        entries.append(KnowledgeIndexEntry(index_id=key, title=title, category="test", file_path=path,
                                          created_at="2026-01-01", updated_at="2026-01-01"))
    sqlite_index.sync_sqlite_knowledge_index(entries, root=tmp_path, local_only=True)
    return entries


def test_source_relevance_and_permission_filter_precede_candidate_limit(tmp_path, monkeypatch):
    phrase = "桥梁拉索振动监测采用双端同步采集"
    entries = index(tmp_path, [(f"noise{i}", phrase[:12], "设备包装及贮存说明") for i in range(8)] + [
        ("target", "测量原理", phrase + "并计算传播时间"),
        ("private", "内部说明", phrase)])
    monkeypatch.setattr(sqlite_index, "_candidate_limit", lambda _: 2)
    result = sqlite_index.search_sqlite_knowledge_index_candidates(
        KnowledgeIndexSearchRequest(query=phrase, search_mode="keyword"), root=tmp_path,
        allowed_index_ids={e.index_id for e in entries if e.index_id != "private"}, readonly=True)
    assert result[0].entry.index_id == "target"
    assert "private" not in {c.entry.index_id for c in result}


def test_chinese_question_recalls_two_character_terms(tmp_path):
    index(tmp_path, [("corrosion", "检验要求", "锈蚀会使壁厚减小。"), ("noise", "设备说明", "包装须保持干燥。")])
    result = sqlite_index.search_sqlite_knowledge_index_candidates(
        KnowledgeIndexSearchRequest(query="怎么检测锈蚀？", search_mode="keyword"), root=tmp_path, readonly=True)
    assert [c.entry.index_id for c in result] == ["corrosion"]


@pytest.mark.parametrize("query", ["%", "_"])
def test_substring_fallback_treats_wildcards_as_literal_text(tmp_path, query):
    index(tmp_path, [("literal", "符号", f"包含字符 {query}。"), ("noise", "其他", "没有所查符号。")])
    result = sqlite_index.search_sqlite_knowledge_index_candidates(
        KnowledgeIndexSearchRequest(query=query, search_mode="keyword"), root=tmp_path, readonly=True)
    assert [c.entry.index_id for c in result] == ["literal"]


def test_unrelated_chinese_question_does_not_match_every_document(tmp_path):
    index(tmp_path, [("mechanical", "设备", "检测锈蚀并测量壁厚。")])
    result = sqlite_index.search_sqlite_knowledge_index_candidates(
        KnowledgeIndexSearchRequest(query="苹果香蕉怎么保存？", search_mode="keyword"), root=tmp_path, readonly=True)
    assert result == []
