"""Isolated regressions for inventory, persisted RAG settings and graph triples."""
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from test_ndt_library import activate, build, library, request
from test_ndt_library_enhancements import embeddings
from app.ndt.kb.chunking import structure_chunks
from app.ndt.kb.graph import graph_view, verified_extraction
from app.ndt.kb.library_schemas import BuildStart, LibrarySearch, Permissions, PolicyPatch, RecipeParameters, RetrievalSettings, TestCase as RecallCase, TestSet as RecallSet


def test_inventory_counts_candidates_and_deduplicates_document_revisions(library):
    body = request(library)
    first = build(library, body)
    catalog = library.catalog()
    assert not catalog["documents"]
    assert len(catalog["inventory"]) == 1
    assert catalog["inventory"][0]["document_type"] == "reference"
    activate(library, first)
    body.files[0].title = "Updated synthetic title"
    second = build(library, body, "second")
    catalog = library.catalog()
    assert len(catalog["inventory"]) == 1
    assert catalog["inventory"][0]["generation"] == second
    assert len(catalog["documents"]) == 1
    activate(library, second, "second-active")
    assert next(item for item in library.catalog()["generations"] if item["id"] == first)["usage"] == "history"


def test_delimiter_roundtrip_literal_split_and_protected_tables():
    parameters = RecipeParameters(chunk_strategy="delimiter", delimiter="\n\n")
    assert RecipeParameters.model_validate_json(parameters.model_dump_json()).delimiter == "\n\n"
    table = "<table>\n<tr><td>A</td></tr>\n\n<tr><td>B</td></tr>\n</table>"
    text = "  First\n\nSecond\n\n" + table + "\n\nLast  "
    blocks = structure_chunks({"pages": [{"page": 1, "text": text}]}, parameters)
    assert len(blocks) == 4
    assert "".join(block["text"] for block in blocks) == text
    assert table in blocks[2]["text"]
    literal = structure_chunks({"pages": [{"page": None, "text": "one.*two.*three"}]}, RecipeParameters(chunk_strategy="delimiter", delimiter=".*"))
    assert [block["text"] for block in literal] == ["one.*", "two.*", "three"]
    with pytest.raises(ValidationError):
        RecipeParameters(chunk_strategy="delimiter", delimiter="")


def test_rag_defaults_are_snapshot_bound_and_explicit_queries_override(library):
    body = request(library, "# A\n检测甲\n\n# B\n检测乙\n\n# C\n检测丙")
    body.retrieval = RetrievalSettings(strategy="keyword", limit=1, candidate_limit=10)
    first = build(library, body)
    activate(library, first)
    assert library.search(LibrarySearch(query="检测"))["count"] == 1
    assert library.search(LibrarySearch(query="检测", limit=3))["count"] == 3
    relevant = library.search(LibrarySearch(query="检测", limit=3))["results"]
    test = library.save_tests(RecallSet(name="saved-limit", cases=[RecallCase(search=LibrarySearch(query="检测"), expected=[hit["evaluation_anchor"] for hit in relevant])]))
    assert library.evaluate(test["id"])["ndcg_labelled"] == 1
    body.retrieval.limit = 2
    second = build(library, body, "second")
    assert library.search(LibrarySearch(query="检测"))["count"] == 1
    assert library.search(LibrarySearch(query="检测"), generation=second, testing=True)["count"] == 2
    assert library.retrieval_settings(first).limit == 1
    with pytest.raises(ValidationError):
        RetrievalSettings(limit=20, candidate_limit=5)


def test_runtime_merges_retained_sources_with_saved_top_k(library, monkeypatch):
    from app.ndt.kb import runtime
    body = request(library, "\n\n".join(f"# {index}\n检测{index}" for index in range(8)))
    body.retrieval = RetrievalSettings(strategy="keyword", limit=8)
    activate(library, build(library, body))
    monkeypatch.setattr(runtime, "LibraryService", lambda *args: library)
    monkeypatch.setattr(runtime, "search_standards", lambda *args: {"results": []})
    monkeypatch.setattr(runtime, "_legacy_materials", lambda *args: [])
    assert runtime.search(library.owner, library.scope, LibrarySearch(query="检测"))["count"] == 8
    assert runtime.search(library.owner, library.scope, LibrarySearch(query="检测", limit=2))["count"] == 2


def test_semantic_mode_uses_threshold_and_never_disguises_keywords(library, embeddings, monkeypatch):
    body = request(library, "# 1 超声\n超声波传播。\n\n# 2 温度\n温度范围。", parameters={"semantic_index": True})
    generation = build(library, body)
    result = library.search(LibrarySearch(query="温度", strategy="semantic", similarity_threshold=0.5), generation=generation, testing=True)
    assert result["count"] == 1 and "超声" in result["results"][0]["content"]
    no_budget = library.search(LibrarySearch(query="温度", strategy="semantic", max_model_calls=0), generation=generation, testing=True)
    assert no_budget["count"] == 0 and no_budget["warnings"]
    monkeypatch.setattr("deerflow.knowledge.embeddings._provider", lambda: SimpleNamespace(embed_query=lambda text: (_ for _ in ()).throw(TimeoutError())))
    monkeypatch.setenv("NDT_QUERY_EMBEDDING_CACHE", "0")  # Exercise a provider failure, not a previous successful vector.
    failed = library.search(LibrarySearch(query="温度", strategy="semantic"), generation=generation, testing=True)
    assert failed["count"] == 0 and failed["warnings"]


@pytest.fixture
def graph_model(monkeypatch):
    calls = []
    monkeypatch.setattr("app.ndt.kb.graph.model_signature", lambda parameters: ("synthetic", "fixed-signature"))
    def invoke(messages):
        calls.append(messages)
        blocks = json.loads(messages[-1].content)
        triples = [{"anchor": block["anchor"], "subject": "超声法", "predicate": "用于", "object": "缺陷检测", "quote": "超声法用于缺陷检测。"}
                   for block in blocks if "超声法用于缺陷检测。" in block["text"]]
        triples += [{"anchor": block["anchor"], "subject": "冲击法", "predicate": "用于", "object": "裂纹检测", "quote": "冲击法用于裂纹检测。"} for block in blocks if "冲击法用于裂纹检测。" in block["text"]]
        return SimpleNamespace(content=json.dumps({"triples": triples}, ensure_ascii=False), usage_metadata={"total_tokens": 10})
    monkeypatch.setattr("app.ndt.kb.graph.create_chat_model", lambda *args, **kwargs: SimpleNamespace(invoke=invoke))
    return calls


def test_graph_extract_store_index_read_pagination_and_revocation(library, graph_model):
    body = request(library, "# 合成方法\n超声法用于缺陷检测。\n\n# 合成应用\n冲击法用于裂纹检测。", method="graph", parameters={"graph_extraction": "model"})
    generation = build(library, body)
    doc = library.documents(generation)[0]
    first = graph_view(library, generation, doc["document_id"], limit=1)
    assert first["total"] == 2 and first["next_offset"] == 1 and first["indexed"]
    assert first["triples"][0]["subject"] == "超声法"
    assert first["triples"][0]["reference"]["generation"] == generation
    assert graph_view(library, generation, doc["document_id"], offset=1, limit=1)["next_offset"] is None
    recalled = library.search(LibrarySearch(query="用于", strategy="graph"), generation=generation, testing=True)
    assert recalled["count"] and "graph:triple" in recalled["results"][0]["route"]
    natural = library.search(LibrarySearch(query="超声法可以用于哪些检测？", strategy="graph", limit=1), generation=generation, testing=True)
    assert natural["count"] == 1 and natural["results"][0]["route"] == "graph:triple"
    build(library, body, "cached")
    assert len(graph_model) == 1
    library.policy(doc["document_id"], PolicyPatch(permissions=Permissions(authorization_source="revoked", display=False), expected_version=0), "revoke")
    with pytest.raises(PermissionError):
        graph_view(library, generation, doc["document_id"])


def test_graph_rejects_unbound_extraction_and_does_not_repeat_unknown_calls(library, graph_model, monkeypatch):
    calls = []
    def invalid(messages):
        calls.append(messages)
        return SimpleNamespace(content='{"triples":[{"anchor":"invented","subject":"A","predicate":"is","object":"B","quote":"A is B"}]}', usage_metadata=None)
    monkeypatch.setattr("app.ndt.kb.graph.create_chat_model", lambda *args, **kwargs: SimpleNamespace(invoke=invalid))
    body = request(library, "# 合成方法\n超声法用于缺陷检测。", method="graph", parameters={"graph_extraction": "model"})
    preview = library.preview(body)
    job = library.start(BuildStart(preview_id=preview["preview_id"], request=body), "invalid")
    library.run(job["id"])
    assert library.job(job["id"])["state"] == "failed"
    retry = library.retry(job["id"], "retry")
    library.run(retry["id"])
    assert library.job(retry["id"])["state"] == "failed" and len(calls) == 1
    assert library.store.state()["active"] is None
    body.files[0].permissions.external_model = False
    with pytest.raises(PermissionError):
        library.preview(body)


def test_graph_constructor_failure_does_not_claim_transmission(library, graph_model, monkeypatch):
    body = request(library, "# 合成方法\n超声法用于缺陷检测。", method="graph", parameters={"graph_extraction": "model"})
    preview = library.preview(body)
    job = library.start(BuildStart(preview_id=preview["preview_id"], request=body), "constructor")
    monkeypatch.setattr("app.ndt.kb.graph.create_chat_model", lambda *args, **kwargs: (_ for _ in ()).throw(TypeError("invalid local settings")))
    library.run(job["id"])
    assert library.job(job["id"])["state"] == "failed"
    with library.db() as db:
        assert db.execute("SELECT count(*) FROM library_model_receipts WHERE key LIKE 'graph:%'").fetchone()[0] == 0


def test_graph_keeps_verified_triples_and_expands_quotes_within_source():
    group = [{"anchor": "a", "text": "近端通道CH0靠近激振位置。两个通道间距为80 cm。"}]
    value = {"triples": [
        {"anchor":"a", "subject":"近端通道CH0", "predicate":"间距", "object":"80 cm", "quote":"两个通道间距为80 cm。"},
        {"anchor":"a", "subject":"杜撰实体", "predicate":"间距", "object":"80 cm", "quote":"两个通道间距为80 cm。"},
    ]}
    triples, rejected, expanded = verified_extraction(value, group)
    assert len(triples) == 1 and rejected == expanded == 1
    assert triples[0]["quote"] == group[0]["text"]


def test_graph_filters_lost_conditions_units_and_self_relations():
    source = "仅当质量门控通过时，子频带才进入评价。\n|配置|传播时延（ms）|\n|钢珠|0.343|\n阶段与阶段分离。"
    rows = [
        {"subject": "子频带", "predicate": "进入", "object": "评价", "quote": "仅当质量门控通过时，子频带才进入评价。"},
        {"subject": "子频带", "predicate": "仅当质量门控通过时进入", "object": "评价", "quote": "仅当质量门控通过时，子频带才进入评价。"},
        {"subject": "钢珠", "predicate": "传播时延为", "object": "0.343", "quote": "|钢珠|0.343|"},
        {"subject": "钢珠", "predicate": "传播时延（ms）", "object": "0.343", "quote": "|钢珠|0.343|"},
        {"subject": "阶段", "predicate": "分离", "object": "阶段", "quote": "阶段与阶段分离。"},
    ]
    triples, rejected, _ = verified_extraction({"triples": [{"anchor": "a", **row} for row in rows]}, [{"anchor": "a", "text": source}])
    assert rejected == 3 and len(triples) == 2
    assert triples[0]["predicate"] == "仅当质量门控通过时进入"
    assert triples[1]["predicate"] == "传播时延（ms）"


def test_graph_sources_ignore_rag_lengths_and_preserve_long_original(library, graph_model):
    from app.ndt.kb.graph import batches
    text = '# 检测资料\n' + ('超声法用于缺陷检测。\n' * 1300)
    body = request(library, text, method='graph', parameters={'graph_extraction': 'model', 'max_graph_calls': 100})
    preview = library.preview(body)
    sources = preview['files'][0]['blocks']
    assert len(sources) == 1 and sources[0]['text'] == text.rstrip()
    assert sources[0]['chunk_role'] == 'source'
    body.files[0].parameters.target_tokens = 100
    body.files[0].parameters.overlap_tokens = 40
    assert library.preview(body)['files'][0]['blocks'] == sources
    groups = batches(sources)
    assert len(groups) > 1
    assert all(len(group) == 1 and len(group[0]['text']) <= 3000 for group in groups)
    assert all(group[0]['anchor'] == sources[0]['anchor'] and group[0]['text'] in text for group in groups)
    reconstructed = groups[0][0]['text'] + ''.join(group[0]['text'][200:] for group in groups[1:])
    assert reconstructed == text.rstrip()
    generation = build(library, body)
    assert library.documents(generation)[0]['chunk_count'] == 0
    _, entries = library.store.entries(generation)
    assert len([entry for entry in entries if entry.entry_type == 'section']) == 1


def test_catalog_retires_replaced_failures_and_already_enabled_candidates(library):
    body = request(library)
    preview = library.preview(body)
    failed = library.start(BuildStart(preview_id=preview['preview_id'], request=body), 'failed')
    with library.db() as db:
        db.execute("UPDATE library_jobs SET state='failed',error='synthetic' WHERE id=?", (failed['id'],))
    first = build(library, body, 'first')
    body.base_generation = first
    # Retaining the original while adding another file must retire its old enable action.
    other = request(library, '# Other\n另一份资料。', title='Other', independent=True)
    other.base_generation = first
    second = build(library, other, 'second')
    activate(library, second)
    catalog = library.catalog()
    assert next(job for job in catalog['jobs'] if job['id'] == failed['id'])['superseded_by']
    assert next(item for item in catalog['generations'] if item['id'] == first)['usage'] == 'history'
    assert catalog['active'] == second
    assert len(catalog['documents']) == 2


def test_catalog_keeps_running_jobs_and_candidates_with_unique_base_documents(library):
    body = request(library, '# 原始\n唯一基础资料。')
    base = build(library, body, 'base')
    graph_body = request(library, '# 新资料\n见 2.1。', title='新资料', independent=True, method='graph')
    graph_body.base_generation = base
    candidate = build(library, graph_body, 'combined')
    pending_preview = library.preview(graph_body)
    running = library.start(BuildStart(preview_id=pending_preview['preview_id'], request=graph_body), 'running')
    # A newer standalone success cannot retire the older candidate's unique base.
    graph_body.base_generation = None
    build(library, graph_body, 'standalone')
    catalog = library.catalog()
    assert next(item for item in catalog['generations'] if item['id'] == candidate)['usage'] == 'pending'
    assert not next(job for job in catalog['jobs'] if job['id'] == running['id']).get('superseded_by')


def test_graph_source_retrieval_returns_matching_late_passage_and_honors_permissions(library, graph_model):
    text = '前言及背景材料。' * 260 + '\n\n超声法用于缺陷检测。仅当校准通过时才可采用检测结果。\n\n' + '附录说明。' * 100
    body = request(library, text, method='graph', parameters={'graph_extraction': 'model'})
    body.files[0].permissions.snippet_chars = 100
    generation = build(library, body)
    hit = library.search(LibrarySearch(query='超声法用于什么检测', strategy='graph'), generation=generation, testing=True)['results'][0]
    assert '超声法用于缺陷检测。仅当校准通过时' in hit['content']
    assert len(hit['content']) <= 100 and hit['context_start'] > 2000 and hit['context_truncated']
    assert text[hit['context_start']:hit['context_start'] + len(hit['content'])] == hit['content']
    assert hit['route'] == 'graph:triple'
    library.policy(hit['reference']['document_id'], PolicyPatch(permissions=Permissions(authorization_source='revoked', snippets=False), expected_version=0), 'revoke-snippets')
    assert library.search(LibrarySearch(query='超声法', strategy='graph'), generation=generation, testing=True)['count'] == 0


def test_graph_read_and_handoff_keep_the_retrieved_window(library, graph_model, monkeypatch):
    from app.ndt.kb import runtime
    from app.ndt.kb.library_schemas import LibraryReference
    from deerflow.runtime.user_context import require_current_user
    text = '前言及背景材料。' * 260 + '\n\n超声法用于缺陷检测。仅当校准通过时才可采用检测结果。'
    body = request(library, text, method='graph', parameters={'graph_extraction': 'model'})
    body.files[0].permissions.snippet_chars = 100
    activate(library, build(library, body))
    hit = library.search(LibrarySearch(query='超声法用于什么检测', strategy='graph'), purpose='external_model')['results'][0]
    ref = LibraryReference.model_validate(hit['reference'])
    read = library.read(ref, purpose='external_model')
    assert read['content'] == hit['content'] and '超声法用于缺陷检测' in read['content']
    assert ref.context_start > 2000
    with pytest.raises(PermissionError):
        library.read(ref.model_copy(update={'context_start': 0, 'context_end': 100}), purpose='external_model')
    monkeypatch.setattr('app.ndt.kb.library.LibraryService', lambda *args: library)
    pack = runtime.knowledge_handoff(str(require_current_user().id),
        [{'tool_calls': [{'id': 'read-1', 'name': 'read_private_evidence', 'args': {'reference': hit['reference']}}]}],
        [{'tool_call_id': 'read-1', 'succeeded': True}])
    assert pack['sources'][0]['content'] == hit['content']
    library.policy(ref.document_id, PolicyPatch(permissions=Permissions(authorization_source='revoked', external_model=False), expected_version=library.store.state()['revision']), 'revoke-window')
    with pytest.raises(PermissionError):
        library.read(ref, purpose='external_model')


def test_graph_extraction_covers_more_than_ten_and_rejects_truncated_conditions():
    source = '\n\n'.join(f'方法{i}用于目标{i}。' for i in range(12))
    rows = [{'anchor':'a', 'subject':f'方法{i}', 'predicate':'用于', 'object':f'目标{i}', 'quote':f'方法{i}用于目标{i}。'} for i in range(12)]
    valid, rejected, _ = verified_extraction({'triples':rows}, [{'anchor':'a','text':source}])
    assert len(valid) == 12 and rejected == 0
    source = '仅当质量门控通过时，子频带才进入评价。\n\n甲部件。\n\n另一方案用于乙目标。\n\n指标甲和指标乙由同一拟合关系导出时，二者不作为独立证据重复计权。'
    rows = [
        {'anchor':'a','subject':'子频带','predicate':'进入','object':'评价','quote':'子频带才进入评价。'},
        {'anchor':'a','subject':'子频带','predicate':'仅当质量门控通过时进入','object':'评价','quote':'子频带才进入评价。'},
        {'anchor':'a','subject':'甲部件','predicate':'用于','object':'乙目标','quote':'另一方案用于乙目标。'},
        {'anchor':'a','subject':'指标甲和指标乙','predicate':'不作为','object':'独立证据重复计权','quote':'指标甲和指标乙由同一拟合关系导出时，二者不作为独立证据重复计权。'},
    ]
    valid, rejected, expanded = verified_extraction({'triples':rows}, [{'anchor':'a','text':source}])
    assert rejected == 3 and expanded == 1 and len(valid) == 1
    assert valid[0]['quote'].startswith('仅当质量门控通过时')
