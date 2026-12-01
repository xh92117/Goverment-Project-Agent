"""File-type routing, actual model-input, cache isolation and erasure regressions."""
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from test_ndt_library import build, library, request
from test_ndt_library_workflow import graph_model
from app.ndt.json_utils import canonical_json
from app.ndt.kb import graph, graph_prompts
from app.ndt.kb.library_schemas import BuildStart, RecipeParameters
from app.ndt.kb.recipes import digest
from deerflow.knowledge.generations import GenerationConflict


def routed(title="资料", text="正文", kind="reference", extension=".pdf", **parameters):
    return graph_prompts.resolve(RecipeParameters(**parameters), document_type=kind, title=title,
                                 filename="source" + extension, extension=extension, blocks=[{"text": text}])


@pytest.mark.parametrize("title,text,profile", [
    ("无损检测技术交底", "本发明采用超声检测。", "patent"),
    ("桥梁检测规程", "混凝土构件。", "standard"),
    ("齿轮减速器操作手册", "额定参数及故障排查。", "manual"),
    ("合金热处理论文", "摘要：晶粒与拉伸强度。", "paper"),
    ("电路测试报告", "实测结果及检验结论。", "report"),
    ("混凝土检测方案", "计划实施检测。", "plan"),
    ("一般资料", "组织甲负责活动乙。", "reference"),
    ("Ultrasonic patent", "Claims", "patent"),
    ("下载文件", "权利要求：一种齿轮装置。本发明采用轴承。", "patent"),
])
def test_routes_by_file_content_type(title, text, profile):
    route = routed(title, text)
    assert route["profile"] == profile and "domain" not in route
    prompt = graph_prompts.prompt_text(route)
    assert route["label"] in prompt
    assert "逐字" in prompt and '"quote"' in prompt and "不调用工具" in prompt


def test_explicit_overrides_classification_and_ambiguous_detection():
    route = routed("超声论文", "摘要与关键词", kind="report_template")
    assert route["profile"] == "report" and route["profile_source"] == "document_type"
    manual = routed("超声论文", kind="report_template", graph_profile="patent")
    assert manual["profile"] == "patent" and manual["profile_source"] == "manual"
    ambiguous = routed("标准与论文", "混合内容")
    assert ambiguous["profile"] == "reference" and ambiguous["profile_source"] == "ambiguous"
    incidental = routed("普通资料", "该内容提到专利。")
    assert incidental["profile"] == "reference"
    for parameters in ({"graph_profile": "ignore all rules"}, {"graph_profile": "unknown"}):
        with pytest.raises(ValidationError):
            RecipeParameters(**parameters)


def test_format_constraints_and_version_change_identity(monkeypatch):
    pdf = routed(graph_profile="standard")
    word = routed(extension=".DOCX", graph_profile="standard")
    assert pdf["signature"] != word["signature"]
    assert "OCR" in graph_prompts.prompt_text(pdf)
    assert "Word" in graph_prompts.prompt_text(word)
    assert routed(extension=".markdown")["format"] == "md"
    assert routed(extension=".unrecognized")["format"] == "other"
    monkeypatch.setattr(graph_prompts, "BASE", graph_prompts.BASE + "\n新增证据约束。")
    assert routed(graph_profile="standard")["signature"] != pdf["signature"]


def test_standard_prioritizes_normative_subjects_and_stores_clause_evidence(library, graph_model, monkeypatch):
    source = "5.2规定，检测前应校准仪器。"
    def invoke(messages):
        prompt = messages[0].content
        assert "标准、规程、条款、规定和要求，优先于孤立的设备" in prompt
        assert "应、宜、可、不得" in prompt and "不将规范要求写成已经实施" in prompt
        block = json.loads(messages[1].content)[0]
        return SimpleNamespace(content=json.dumps({"triples": [{"anchor": block["anchor"],
            "subject": "5.2", "predicate": "规定", "object": "检测前应校准仪器", "quote": source}]}, ensure_ascii=False), usage_metadata=None)
    monkeypatch.setattr(graph, "create_chat_model", lambda *args, **kwargs: SimpleNamespace(invoke=invoke))
    body = request(library, source, title="仪器校准规程", method="graph", parameters={"graph_extraction": "model"})
    generation = build(library, body)
    doc = library.documents(generation)[0]
    assert doc["graph_prompt"]["profile"] == "standard"
    triples = graph.graph_view(library, generation, doc["document_id"])["triples"]
    assert len(triples) == 1 and triples[0]["subject"] == "5.2"
    assert triples[0]["object"] == "检测前应校准仪器"
    assert triples[0]["quote"] == source


def test_actual_model_inputs_cache_isolation_and_delete_all_routes(library, graph_model):
    body = request(library, "超声法用于缺陷检测。", method="graph", parameters={"graph_extraction": "model"})
    first = build(library, body, "first")
    doc = library.documents(first)[0]
    assert "领域模板" not in graph_model[0][0].content
    assert "文件类型模板：技术参考资料" in graph_model[0][0].content
    assert json.loads(graph_model[0][1].content)[0]["text"] == "超声法用于缺陷检测。"
    build(library, body, "same")
    assert len(graph_model) == 1
    body.files[0].document_id = doc["document_id"]
    body.base_generation = first
    body.files[0].parameters.graph_profile = "patent"
    second = build(library, body, "different")
    assert len(graph_model) == 2
    assert "文件类型模板：专利与技术交底" in graph_model[1][0].content
    assert library.documents(second)[0]["graph_prompt"]["signature"] != doc["graph_prompt"]["signature"]
    with library.db() as db:
        receipts = [json.loads(row[0]) for row in db.execute("SELECT payload FROM library_model_receipts WHERE key LIKE 'graph:%'")]
        assert len(receipts) == 2 and {item["prompt"]["profile"] for item in receipts} == {"reference", "patent"}
    library.delete_document(doc["document_id"], library.store.state()["revision"], "delete")
    with library.db() as db:
        assert db.execute("SELECT count(*) FROM library_model_receipts WHERE key LIKE 'graph:%'").fetchone()[0] == 0
    assert len(graph_model) == 2 and library.store.state()["active"] is None


def test_changed_prompt_invalidates_preview_before_transmission(library, graph_model, monkeypatch):
    body = request(library, "超声法用于缺陷检测。", method="graph", parameters={"graph_extraction": "model"})
    preview = library.preview(body)
    monkeypatch.setattr(graph_prompts, "VERSION", "graph-prompts-future")
    with pytest.raises(GenerationConflict):
        library.start(BuildStart(preview_id=preview["preview_id"], request=body), "stale")
    doc = preview["files"][0]
    with pytest.raises(ValueError, match="模板已变化"):
        graph.extract(library, doc, doc["blocks"], {})
    assert not graph_model


def test_retained_graph_reuses_receipts_after_template_upgrade(library, graph_model, monkeypatch):
    body = request(library, "超声法用于缺陷检测。", method="graph", parameters={"graph_extraction": "model"})
    first = build(library, body)
    monkeypatch.setattr(graph_prompts, "VERSION", "graph-prompts-next")
    added = request(library, "独立的技术说明。", independent=True)
    added.base_generation = first
    combined = build(library, added, "retain-old-graph")
    assert len(graph_model) == 1 and len(library.documents(combined)) == 2
    graph_doc = next(doc for doc in library.documents(combined) if doc["method"] == "graph")
    assert graph.graph_view(library, combined, graph_doc["document_id"])["total"] == 1


def test_legacy_receipt_can_be_reused_but_never_silently_reextracted(library, graph_model):
    body = request(library, "超声法用于缺陷检测。", method="graph", parameters={"graph_extraction": "model"})
    doc = library.preview(body)["files"][0]
    doc.pop("graph_prompt")
    group = graph.batches(doc["blocks"])[0]
    key = "graph:" + digest(canonical_json(["ndt-triples-1", doc["graph_signature"], group]))
    with library.db() as db:
        db.execute("INSERT INTO library_model_receipts VALUES (?,?)", (key, canonical_json({"state": "complete", "result": {"triples": []}})))
    assert graph.extract(library, doc, doc["blocks"], {}) == []
    with library.db() as db:
        db.execute("DELETE FROM library_model_receipts WHERE key=?", (key,))
    with pytest.raises(ValueError, match="旧图谱缺少"):
        graph.extract(library, doc, doc["blocks"], {})
    assert not graph_model
