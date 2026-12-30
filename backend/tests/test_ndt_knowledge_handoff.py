"""Real local read/permission checks; no external model calls."""

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage

from app.ndt.kb.handoff import KnowledgeHandoffStore, record_knowledge_result, validate_claims
from app.ndt.kb.library_schemas import LibraryReference, LibrarySearch, Permissions, PolicyPatch
from app.ndt.kb.schemas import EvidenceRead
from test_ndt_graph_paths import relation_model  # noqa: F401
from test_ndt_library import activate, build, library as library, request  # noqa: F401
from test_ndt_phase_approvals import setup
from test_ndt_llm_wiki import wiki_model, wiki_request  # noqa: F401
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt


def observe(info, call_id, data, name="read_private_evidence", args=None):
    return record_knowledge_result(info, {"id": call_id, "name": name, "args": args or {}},
        ToolMessage(content=json.dumps(data, ensure_ascii=False), tool_call_id=call_id))


def test_lead_requires_read_original_for_the_requested_clause():
    from app.ndt.agent import _observed_lookup
    from app.ndt.delivery_goals import clause_goals

    target = clause_goals("核对 GB 5000-2025 第5.2条的原文")
    assert len(target) == 1
    action = {"operation": "lookup_public_standards", "state": "succeeded",
              "output_refs": {"evidence": [{"standard_id": "candidate"}]}}
    delegation = {"delegation_receipt": {"actions": [action]}}
    assert not _observed_lookup(delegation, standard=True, clauses=target)
    action["operation"] = "read_public_standard"
    assert not _observed_lookup(delegation, standard=True, clauses=target)

    packet = {"status": "available", "sources": [{"content": "有已读原文。",
        "metadata": {"standard_number": "GB 5000-2024", "number": "5.2"}}]}
    delegation["knowledge_evidence"] = packet
    assert not _observed_lookup(delegation, standard=True, clauses=target)
    packet["sources"][0]["metadata"]["standard_number"] = "GB 5000-2025"
    assert _observed_lookup(delegation, standard=True, clauses=target)


def test_only_bound_standard_reads_reach_the_lead_handoff():
    from app.ndt.worker_runner import _standard_handoff_results

    messages = [{"tool_calls": [
        {"name": "read_public_standard", "id": "selected"},
        {"name": "ndt_action", "args": {"action": {"operation": "read_private_standard"}}, "id": "unselected"},
        {"name": "read_public_evidence", "id": "other"},
    ]}]
    rows = [{"tool_call_id": cid, "succeeded": True} for cid in ("selected", "unselected", "other")]
    report = {"knowledge_access": {}, "knowledge_claims": [{"sources": [{"actual_source_call_id": "selected"}]}]}
    assert _standard_handoff_results(messages, rows, report) == [rows[0], rows[2]]
    assert _standard_handoff_results(messages, rows, {"knowledge_access": {}, "knowledge_claims": []}) == [rows[2]]
    assert _standard_handoff_results(messages, rows, {}) == rows


@pytest.mark.parametrize("name", ["search_public_standards", "search_private_standards", "search_public_knowledge", "search_private_knowledge"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_search_candidates_are_explicitly_unread_without_changing_content(name, wrapped):
    from app.ndt.kb.handoff import annotate_knowledge_result
    data = {"results": [{"reference": {"anchor": "candidate"}, "content": "候选条款，尚未读取。"}]}
    payload = {"state": "succeeded", "data": data} if wrapped else data
    raw = ToolMessage(content=json.dumps(payload, ensure_ascii=False), tool_call_id="search")
    identifiers = record_knowledge_result({}, {"id": "search", "name": name, "args": {}}, raw)
    projected = json.loads(annotate_knowledge_result(raw, identifiers).content)
    view = projected["data"] if wrapped else projected
    assert view["citation_status"].startswith("candidates_only")
    assert view["results"][0] == {**data["results"][0], "read_required_for_citation": True}
    assert "source_call_id" not in view["results"][0]
    assert json.loads(raw.content) == payload


def original(library, text="# 条件\n仅在规定条件下采用 1.5 mm；其他条件待核验。"):
    activate(library, build(library, request(library, text)))
    refs = [hit["reference"] for hit in library.search(LibrarySearch(query="条件", limit=20), purpose="external_model")["results"]]
    return refs


def test_claims_require_successful_original_reads_and_exact_quotes(ndt, library):
    ref = original(library)[0]
    data = library.read(LibraryReference.model_validate(ref), purpose="external_model")
    observations = {}
    observe(observations, "read-1", data)
    claim = {"statement": "该数值有适用条件。", "sources": [{"source_call_id": "read-1", "quote": "仅在规定条件下采用 1.5 mm"}], "limitations": "其他条件待核验。"}
    checked = validate_claims(library.owner, [claim], observations, complete=True)
    assert checked["status"] == "bindings_verified"
    assert checked["claims"][0]["sources"][0]["reference"] == ref
    assert checked["semantic_status"] == "lead_review_required"
    assert validate_claims(library.owner, [], observations, complete=True)["status"] == "rejected"
    bad = copy.deepcopy(claim)
    bad["sources"][0]["quote"] = "无条件采用 1.5 mm"
    assert validate_claims(library.owner, [bad], observations, complete=True)["status"] == "rejected"
    bad["sources"][0].update(source_call_id="failed-read", quote="仅在规定条件下采用 1.5 mm")
    assert validate_claims(library.owner, [bad], observations, complete=True)["status"] == "rejected"
    observations["knowledge_reads"]["read-1"]["kind"] = "llm_wiki_summary"
    assert "original_required" in validate_claims(library.owner, [claim], observations, complete=True)["issues"][0]


def test_multi_document_bindings_keep_distinct_conditions_for_lead_review(ndt, library):
    from app.ndt.kb.library_schemas import BuildRequest
    first = request(library, "# 条件 A\n仅试验条件 A 使用 1.5 mm。", title="条件 A 的合成资料").files[0]
    second = request(library, "# 条件 B\n仅试验条件 B 使用 2.0 mm。", title="条件 B 的合成资料").files[0]
    activate(library, build(library, BuildRequest(files=[first, second])))
    hits = library.search(LibrarySearch(query="条件", limit=20), purpose="external_model")["results"]
    observations, claims = {}, []
    for index, hit in enumerate(hits):
        data = library.read(LibraryReference.model_validate(hit["reference"]), purpose="external_model")
        observe(observations, f"read-{index}", data)
        claims.append({"statement": "仅在该原文明确的试验条件下适用。", "sources": [{"source_call_id": f"read-{index}", "quote": data["content"]}],
            "limitations": "不同资料中的数值不能合并为通用阈值。"})
    checked = validate_claims(library.owner, claims, observations, complete=True)
    assert checked["status"] == "bindings_verified"
    refs = [claim["sources"][0]["reference"] for claim in checked["claims"]]
    assert len({ref["document_id"] for ref in refs}) == 2
    assert all(claim["semantic_status"] == "lead_review_required" for claim in checked["claims"])


@pytest.mark.parametrize("wrapped", [False, True])
def test_context_quotes_report_each_wrong_binding_and_require_separate_reads(ndt, library, wrapped):
    from app.ndt.kb.handoff import annotate_knowledge_result
    from app.ndt.kb.library_schemas import BuildRequest

    texts = ["条件甲仅用于对象甲。", "条件乙仅用于对象乙。", "条件丙仅用于对象丙。"]
    files = [request(library, text, title=f"独立原文{index}").files[0] for index, text in enumerate(texts)]
    activate(library, build(library, BuildRequest(files=files)))
    hits = library.search(LibrarySearch(query="条件", limit=20), purpose="external_model")["results"]
    sources = [library.read(LibraryReference.model_validate(next(hit["reference"] for hit in hits if text in hit["content"])),
                            purpose="external_model") for text in texts]
    main = {**sources[0], "related": {"context": copy.deepcopy(sources[1:])}}
    payload = {"state": "succeeded", "data": main} if wrapped else main
    raw = ToolMessage(content=json.dumps(payload, ensure_ascii=False), tool_call_id="main-read")
    observations = {}
    identifiers = record_knowledge_result(observations, {"id": "main-read", "name": "read_private_standard", "args": {}}, raw)
    annotated = json.loads(annotate_knowledge_result(raw, identifiers).content)
    view = annotated["data"] if wrapped else annotated
    assert json.loads(raw.content) == payload
    assert view["content"] == sources[0]["content"] and view["reference"] == sources[0]["reference"]
    assert view["source_call_id_scope"].startswith("content_only")
    assert all(item["read_required_for_citation"] and "source_call_id" not in item for item in view["related"]["context"])
    for context, source in zip(view["related"]["context"], sources[1:], strict=True):
        assert "content" not in context
        assert {key: value for key, value in context.items() if key != "read_required_for_citation"} == {
            key: value for key, value in source.items() if key != "content"}
    claims = [{"statement": text, "sources": [{"source_call_id": "source_1", "quote": text}]} for text in texts[1:]]
    rejected = validate_claims(library.owner, claims, observations, complete=True)
    assert rejected["status"] == "rejected" and rejected["binding_error_count"] == 2
    assert rejected["binding_errors"] == [
        {"field": f"knowledge_claims.{index}.sources.0", "source_call_id": "source_1", "reason": "quote_not_verbatim"}
        for index in range(2)]
    assert not rejected["binding_errors_truncated"] and "partial" in rejected["repair_instructions"]
    assert len(rejected["binding_sources"]) == 1 and not rejected["binding_sources_truncated"]
    repair_source = rejected["binding_sources"][0]
    assert repair_source["source_call_id"] == "source_1"
    assert repair_source["reference"] == sources[0]["reference"]
    assert repair_source["content"] == sources[0]["content"]
    assert all(text not in repair_source["content"] for text in texts[1:])
    bounded = validate_claims(library.owner, [claims[0]] * 17, observations, complete=True)
    assert bounded["binding_error_count"] == 17 and len(bounded["binding_errors"]) == 16 and bounded["binding_errors_truncated"]
    for index, source in enumerate(sources[1:], start=2):
        own_id = observe(observations, f"related-read-{index}", source)
        own_result = ToolMessage(content=json.dumps(source, ensure_ascii=False), tool_call_id=f"related-read-{index}")
        assert json.loads(annotate_knowledge_result(own_result, own_id).content)["content"] == source["content"]
        claims[index - 2]["sources"][0]["source_call_id"] = own_id["source_call_id"]
    assert validate_claims(library.owner, claims, observations, complete=True)["status"] == "bindings_verified"
    observations["knowledge_reads"]["related-read-2"]["content_hash"] = "changed-after-observation"
    changed = validate_claims(library.owner, claims, observations, complete=True)
    assert changed["status"] == "rejected" and changed["binding_errors"][0]["reason"] == "source_changed"
    assert changed["binding_sources"] == []


def test_wiki_requires_page_navigation_and_its_original_instead_of_search_summary(ndt, library, wiki_model):  # noqa: F811
    activate(library, build(library, wiki_request(library)))
    result = library.search(LibrarySearch(query="超声检测用途", strategy="wiki"), purpose="external_model")
    hit = next(hit for hit in result["results"] if "超声检测用途" in hit["content"])
    info = {}
    observe(info, "search", result, "search_private_knowledge", {"search": {"strategy": "wiki"}})
    raw = library.read(LibraryReference.model_validate(hit["wiki"]["sources"][0]["reference"]), purpose="external_model")
    observe(info, "raw", raw)
    claim = {"statement": "采用检测结果须通过校准。", "sources": [{"source_call_id": "source_1", "quote": "仅当校准通过时才可采用检测结果。"}]}
    assert "wiki_page_required" in validate_claims(library.owner, [claim], info, complete=True)["issues"][0]
    page = library.read(LibraryReference.model_validate(hit["reference"]), purpose="external_model")
    observe(info, "page", page)
    assert "wiki_navigation_required_or_explained" in validate_claims(library.owner, [claim], info, complete=True)["issues"][0]
    assert validate_claims(library.owner, [claim], info, complete=True,
        wiki_navigation_not_needed_reason="本测试分支仅查询单个事实，不要求关联页。")["status"] == "bindings_verified"
    linked = library.read(LibraryReference.model_validate(page["wiki"]["links"][0]["reference"]), purpose="external_model")
    observe(info, "linked", linked)
    navigation = [{"page_source_call_id": "source_2", "linked_source_call_id": "source_3"}]
    assert "wiki_original_required" in validate_claims(library.owner, [claim], info, complete=True, wiki_navigation=navigation)["issues"][0]
    linked_raw = library.read(LibraryReference.model_validate(linked["wiki"]["sources"][0]["reference"]), purpose="external_model")
    observe(info, "linked-raw", linked_raw)
    checked = validate_claims(library.owner, [claim], info, complete=True, wiki_navigation=navigation)
    assert checked["status"] == "bindings_verified" and checked["access_checks"]["wiki_page_reads"] == 2
    assert checked["access_checks"]["wiki_navigation"][0]["linked_reference"] == linked["reference"]
    rejected = validate_claims(library.owner, [claim], info, complete=True,
        wiki_navigation=[{"page_source_call_id": "source_2", "linked_source_call_id": "source_1"}])
    assert "wiki_navigation_invalid" in rejected["issues"][0]
    assert navigation[0] in rejected["valid_read_navigation"]
    assert linked["reference"] in rejected["retrieved_links_to_read"][0]["linked_references"]


def test_wiki_search_model_view_defers_navigation_without_changing_raw_evidence(ndt, library, wiki_model):  # noqa: F811
    from app.ndt.kb.handoff import project_search_messages
    activate(library, build(library, wiki_request(library)))
    result = library.search(LibrarySearch(query="超声检测用途", strategy="wiki"), purpose="external_model")
    message = ToolMessage(name="search_private_knowledge", tool_call_id="search", content=json.dumps(result))
    view = json.loads(project_search_messages([message])[0].content)
    assert json.loads(message.content) == result
    assert view["results"][0]["reference"] == result["results"][0]["reference"]
    assert view["results"][0]["preview"]["full_page_read_required"]
    assert "sources" not in view["results"][0]["wiki"]
    assert view["results"][0]["wiki"]["source_count"] == len(result["results"][0]["wiki"]["sources"])
    original = library.read(LibraryReference.model_validate(result["results"][0]["wiki"]["sources"][0]["reference"]), purpose="external_model")
    read_message = ToolMessage(name="read_private_evidence", tool_call_id="read", content=json.dumps(original))
    assert project_search_messages([read_message])[0] is read_message


def test_stage_schema_errors_are_compact_and_report_actual_count(tmp_path):
    async def run():
        engine, _, controller = await setup(tmp_path)
        try:
            from app.ndt.approvals import ApprovalMiddleware
            child = await controller.child(key="oversized", assignment="读取片段", tools=[])
            child.info["require_stage_report"] = True
            tool = ApprovalMiddleware(controller, child=child).tools[0]
            claim = {"statement": "合成事实", "sources": [{"source_call_id": "source_1", "quote": "DO_NOT_ECHO_RAW_ARGUMENTS"}]}
            result = await tool.ainvoke({"outcome": "complete", "summary": "简短概述", "remaining": [], "knowledge_claims": [claim] * 65})
            assert len(result) < 2000 and "DO_NOT_ECHO_RAW_ARGUMENTS" not in result
            feedback = json.loads(result)
            assert feedback["reason"] == "invalid_stage_report"
            assert feedback["issues"][0]["provided_items"] == 65 and feedback["max_knowledge_claims"] == 64
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_graph_stops_repeated_schema_errors_without_another_provider_call(tmp_path):
    async def run():
        from langchain.agents import create_agent
        from langchain_core.messages import AIMessage, HumanMessage
        from test_ndt_review_20260917 import CaptureModel
        from app.ndt.approvals import ApprovalMiddleware
        engine, store, controller = await setup(tmp_path)
        try:
            child = await controller.child(key="schema-loop", assignment="提交原文交接", tools=[])
            child.info["require_stage_report"] = True
            middleware = ApprovalMiddleware(controller, child=child)
            claim = {"statement": "合成事实", "sources": [{"source_call_id": "source_1", "quote": "合成原文"}]}
            args = {"outcome": "complete", "summary": "概述", "remaining": [], "knowledge_claims": [claim] * 65}
            model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "stage_progress", "id": f"bad-{i}", "args": args}]) for i in range(3)])
            graph = create_agent(model=model, tools=middleware.tools, middleware=[middleware])
            result = await graph.ainvoke({"messages": [HumanMessage(content="提交交接")]}, {"recursion_limit": 40})
            assert len(model.captured) == 3
            assert child.info["knowledge_claim_failures"] == 3
            assert child.info["stage_report"]["outcome"] == "blocked"
            assert result["messages"][-1].additional_kwargs["stage_blocked"]
            assert await store.list() == []
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_claim_graph_path_requires_every_exact_original_span(ndt, library, relation_model):  # noqa: F811
    activate(library, build(library, request(library, "标定方法采用激振锤。\n\n激振锤嵌设钢珠。\n\n钢珠具有直径。",
        method="graph", parameters={"graph_extraction": "model"})))
    result = library.search(LibrarySearch(query="标定方法", strategy="graph", graph_depth=2), purpose="external_model")
    path = result["results"][0]["citation_path"]
    observations = {}
    observe(observations, "search-1", result, "search_private_knowledge", {"search": {"strategy": "graph"}})
    for index, edge in enumerate(path):
        if index == 0:
            observe(observations, "read-0", library.read(LibraryReference.model_validate(edge["source"]), purpose="external_model"))
    claim = {"statement": "关联路径连接标定方法、激振锤和钢珠，不能据此推导因果。", "sources": [{"source_call_id": "read-0", "quote": "标定方法采用激振锤。"}], "graph_search_call_id": "search-1"}
    assert "graph_path_unread" in validate_claims(library.owner, [claim], observations, complete=True)["issues"][0]
    observe(observations, "read-1", library.read(LibraryReference.model_validate(path[1]["source"]), purpose="external_model"))
    assert validate_claims(library.owner, [claim], observations, complete=True)["status"] == "bindings_verified"
    unbound = dict(claim, graph_search_call_id=None)
    assert "graph_path_binding_required" in validate_claims(library.owner, [unbound], observations, complete=True)["issues"][0]
    claim["graph_search_call_id"] = "wrong-search"
    rejected = validate_claims(library.owner, [claim], observations, complete=True)
    assert rejected["available_graph_paths"][0] == {"graph_search_call_id": "search_1", "graph_hit_index": 0, "steps": len(path)}


def test_stage_report_rejects_unbound_claims_before_recording_complete(ndt, library, tmp_path):
    async def run():
        engine, _, controller = await setup(tmp_path)
        try:
            from app.ndt.approvals import ApprovalMiddleware
            child = await controller.child(key="claims", assignment="核验条件", tools=["read_private_evidence"])
            child.info["require_stage_report"] = True
            middleware = ApprovalMiddleware(controller, child=child)
            data = library.read(LibraryReference.model_validate(original(library)[0]), purpose="external_model")
            annotated = middleware._record_success("success-key", {"id": "read-1", "name": "read_private_evidence", "args": {}},
                ToolMessage(content=json.dumps(data), tool_call_id="read-1"))
            read_id = json.loads(annotated.content)["source_call_id"]
            assert read_id == "source_1"
            assert json.loads(annotated.content)["reference"] == data["reference"]
            args = {"outcome": "complete", "summary": "已回答适用条件。", "remaining": []}
            rejected = json.loads(await middleware.tools[0].ainvoke(args))
            assert rejected["status"] == "rejected" and not child.info.get("stage_report")
            args["knowledge_claims"] = [{"statement": "数值有条件限制。", "sources": [{"source_call_id": read_id, "quote": "仅在规定条件下采用 1.5 mm"}]}]
            accepted = json.loads(await middleware.tools[0].ainvoke(args))
            assert accepted["status"] == "recorded" and child.info["stage_report"]["outcome"] == "complete"
            assert child.info["stage_report"]["knowledge_claims"][0]["sources"][0]["reference"] == data["reference"]
            assert child.info["stage_report"]["knowledge_claims"][0]["sources"][0]["actual_source_call_id"] == "read-1"
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_repair_original_reaches_next_model_call_and_exact_binding_still_required(ndt, library, tmp_path):
    async def run():
        from langchain.agents import create_agent
        from langchain_core.messages import AIMessage, HumanMessage
        from test_ndt_review_20260917 import CaptureModel
        from app.ndt.approvals import ApprovalMiddleware
        engine, _, controller = await setup(tmp_path)
        try:
            child = await controller.child(key="repair-original", assignment="核验条件", tools=[])
            child.info["require_stage_report"] = True
            middleware = ApprovalMiddleware(controller, child=child)
            source = library.read(LibraryReference.model_validate(original(library)[0]), purpose="external_model")
            observe(child.info, "original-read", source)
            invalid = {"outcome": "complete", "summary": "无条件适用。", "remaining": [], "knowledge_claims": [
                {"statement": "无条件适用。", "sources": [{"source_call_id": "source_1", "quote": "未读取的候选断言"}]}]}
            corrected = {"outcome": "complete", "summary": "仅在原文条件下适用。", "remaining": [], "knowledge_claims": [
                {"statement": "数值有条件限制。", "sources": [{"source_call_id": "source_1", "quote": source["content"]}]}]}
            model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "stage_progress", "id": key, "args": args}])
                for key, args in [("invalid", invalid), ("corrected", corrected)]])
            graph = create_agent(model=model, tools=middleware.tools, middleware=[middleware])
            await graph.ainvoke({"messages": [HumanMessage(content="说明适用条件并引用原文。") ]}, {"recursion_limit": 40})
            assert len(model.captured) == 2
            feedback = next(json.loads(m.content) for m in model.captured[1] if isinstance(m, ToolMessage) and m.name == "stage_progress")
            assert feedback["status"] == "rejected" and feedback["binding_sources"][0]["content"] == source["content"]
            assert "未读取的候选断言" not in json.dumps(feedback, ensure_ascii=False)
            assert child.info["knowledge_claim_failures"] == 1
            report = child.info["stage_report"]
            assert report["outcome"] == "complete"
            assert report["knowledge_claims"][0]["sources"][0]["reference"] == source["reference"]
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_repeated_invalid_bindings_stop_without_claiming_completion(tmp_path):
    async def run():
        engine, _, controller = await setup(tmp_path)
        try:
            from app.ndt.approvals import ApprovalMiddleware
            child = await controller.child(key="bad-claims", assignment="核验原文", tools=["read_private_evidence"])
            child.info.update(require_stage_report=True, knowledge_search_hits=True)
            tool = ApprovalMiddleware(controller, child=child).tools[0]
            responses = [json.loads(await tool.ainvoke({"outcome": "complete", "summary": "缺少原文绑定。", "remaining": []})) for _ in range(3)]
            assert [item["retry_allowed"] for item in responses] == [True, True, False]
            assert child.info["stage_report"]["outcome"] == "blocked"
            assert child.info["stage_report"]["knowledge_binding_status"] == "failed"
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_paging_restores_only_same_scope_and_rechecks_every_source(ndt, library):
    from deerflow.runtime.serialization import public_event_record, serialize, serialize_channel_values

    refs = original(library, "\n\n".join(f"# 条件 {i}\n合成资料 {i}，仅在规定条件下适用。" for i in range(18)))
    assert len(refs) == 18
    store = KnowledgeHandoffStore(library.owner, "thread-a", "project-a")
    packet = store.create([EvidenceRead(reference=ref, purpose="external_model") for ref in refs])
    assert packet["status"] == "paged" and packet["page_count"] == 2
    assert not store.verify_complete(packet)
    first = store.read_page(packet["handoff_id"], packet["manifest_sha256"], 0)
    assert len(first["sources"]) == 16 and first["next_page"] == 1
    assert not store.verify_complete(packet)
    message = asyncio.run(store.tool().ainvoke({"type": "tool_call", "id": "proof-page", "name": "read_knowledge_handoff",
        "args": {"handoff_id": packet["handoff_id"], "manifest_sha256": packet["manifest_sha256"], "page": 1}}))
    last = json.loads(message.content)
    for public in (serialize((message, {}), mode="messages")[0], serialize_channel_values({"messages": [message]})["messages"][0],
                   public_event_record({"content": message.model_dump(), "metadata": {"caller": "lead_agent"}}, ndt_run=True)["content"]):
        assert public["tool_call_id"] == "proof-page" and public["status"] == "success"
        assert "sources" not in public["content"] and "合成资料" not in str(public)
    assert len(last["sources"]) == 2 and last["all_pages_read"]
    assert store.verify_complete(packet)
    restored = KnowledgeHandoffStore(library.owner, "thread-b", "project-a")
    restored.adopt_saved_plan(packet)
    assert not restored.verify_complete(packet)
    for page in (0, 1):
        restored.read_page(packet["handoff_id"], packet["manifest_sha256"], page)
    assert restored.verify_complete(packet)
    with pytest.raises(PermissionError):
        KnowledgeHandoffStore(library.owner, "thread-b", "other-project").adopt_saved_plan(packet)
    with pytest.raises(PermissionError):
        store.read_page(packet["handoff_id"], "0" * 64, 0)
    library.policy(refs[0]["document_id"], PolicyPatch(permissions=Permissions(authorization_source="revoked", external_model=False), expected_version=1), "revoke-paging")
    with pytest.raises(PermissionError):
        store.verify_complete(packet)
    with pytest.raises(PermissionError):
        restored.read_page(packet["handoff_id"], packet["manifest_sha256"], 0)


def test_paging_manifest_tamper_and_saved_plan_keep_sources_out_of_preview(ndt, library):
    from app.ndt.planning import _persisted_result
    ref = original(library)[0]
    store = KnowledgeHandoffStore(library.owner, "thread-a", "project-a")
    packet = store.create([EvidenceRead(reference=ref, purpose="external_model")])
    saved = _persisted_result({"data": {"answer": "结论", "knowledge_evidence": packet}})["data"]["knowledge_evidence"]
    assert saved["status"] == "paged" and saved["sources"] == []
    assert saved["_review_snapshot"]["references"] == [ref]
    store.state[packet["handoff_id"]]["references"][0]["anchor"] = "tampered"
    with pytest.raises(PermissionError):
        store.verify_complete(packet)


def test_lead_cannot_deliver_until_actual_page_results_are_in_context(ndt, library):
    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.tools import StructuredTool
    from langgraph.runtime import Runtime
    from app.ndt.agent import LEAD_REVIEW_TOOL, FormalDraftDelegationMiddleware
    from app.ndt.kb.handoff import KnowledgeReviewMiddleware
    from app.ndt.model_call import ServerResponse, lock_tool

    refs = original(library, "\n\n".join(f"# 条件 {i}\n合成条件 {i}。" for i in range(18)))
    store = KnowledgeHandoffStore(library.owner, "thread-a", "project-a")
    packet = store.create([EvidenceRead(reference=ref, purpose="external_model") for ref in refs])
    receipt = {"state": "succeeded", "data": {"answer": "有条件限制", "execution_status": "completed",
        "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1"}, "knowledge_evidence": packet}}
    messages = [HumanMessage(content="解释资料的条件", id="current-user"), AIMessage(content="", tool_calls=[{
        "name": "ndt_action", "id": "delegate", "args": {"action": {"operation": "delegate_temporary",
            "role": "资料审阅", "task": "解释资料的条件", "user_goal_ids": ["g1"]}}}]),
        ToolMessage(name="ndt_action", tool_call_id="delegate", content=json.dumps(receipt))]
    tools = [StructuredTool.from_function(lambda action: action, name="ndt_action", description="Delegate"), store.tool()]
    final = AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "final", "args": {
        "kind": "professional", "answer": "已核对资料的条件限制。", "source_call_ids": ["delegate"]}}])

    async def exercise():
        captured = []
        async def handler(request):
            captured.append(request)
            return ModelResponse(result=[final])
        middleware = FormalDraftDelegationMiddleware()
        reviewer = KnowledgeReviewMiddleware(store)

        async def deliver(_):
            return messages[2]

        await middleware.awrap_tool_call(SimpleNamespace(tool_call=messages[1].tool_calls[0], state={"messages": messages[:2]}), deliver)

        def request():
            return ModelRequest(model=None, tools=tools, messages=messages, state={"messages": messages})

        async def reviewed(request):
            return await reviewer.awrap_model_call(request, handler)
        locked = lock_tool(request(), "ndt_delivery", [LEAD_REVIEW_TOOL])
        stopped = await middleware.awrap_model_call(locked, reviewed)
        assert isinstance(stopped, ServerResponse) and not captured
        assert stopped.result[-1].additional_kwargs["knowledge_review_stopped"]
        forged = request().override(runtime=Runtime(context={"__ndt_tool_lock": "research_review"}))
        rejected = await middleware.awrap_model_call(forged, reviewed)
        assert captured[-1].tool_choice == "read_knowledge_handoff"
        assert not isinstance(rejected, ServerResponse)
        assert rejected.result[-1].content != "已核对资料的条件限制。"
        for page in range(packet["page_count"]):
            result = store.read_page(packet["handoff_id"], packet["manifest_sha256"], page)
            messages.append(AIMessage(content="", tool_calls=[{"name": "read_knowledge_handoff", "id": f"page-{page}", "args": {
                "handoff_id": packet["handoff_id"], "manifest_sha256": packet["manifest_sha256"], "page": page}}]))
            messages.append(ToolMessage(name="read_knowledge_handoff", tool_call_id=f"page-{page}", content=json.dumps(result)))
        accepted = await middleware.awrap_model_call(request(), reviewed)
        assert accepted.result[-1].content == "已核对资料的条件限制。"
    asyncio.run(exercise())
