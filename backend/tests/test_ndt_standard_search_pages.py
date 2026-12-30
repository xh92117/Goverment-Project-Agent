"""Finite candidate pages, diagnostics and source validity at actual tool boundaries."""

import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from test_ndt_corpus_review_fixes import migrated as migrated
from test_ndt_stage2 import publish
from test_ndt_stage2 import service as service
from test_ndt_stage3 import current
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.kb.runtime import standalone_tools, standard_search
from app.ndt.kb.schemas import StandardsLookup
from app.ndt.kb.search_results import current_search_scope
from app.ndt.kb.service import StandardsService
from app.ndt.kb.standard_context import project_standard_search_result


async def controller(ndt, *, saved=None, run_id="search-run"):
    from app.ndt.approval_store import ApprovalStore
    from app.ndt.approvals import ApprovalRuntime
    from deerflow.config.app_config import get_app_config

    store = ApprovalStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id, run_id=run_id)
    control = ApprovalRuntime(store, config={"context": {"ndt_auto_approve_tools": False}}, app_config=get_app_config(), saved=saved)
    await control.initialize()
    return control


@contextmanager
def search_scope(control, phase="worker-a"):
    token = current_search_scope.set((control, phase))
    try:
        yield
    finally:
        current_search_scope.reset(token)


def search_tool(ndt, entry):
    items = ndt.knowledge_tools() if entry == "project" else standalone_tools(ndt.thread_id)
    return next(item for item in items if item.name == "search_public_standards")


async def invoke(tool, entry, query):
    result = await tool.ainvoke({"search" if entry == "project" else "search_request": query})
    return result.get("data", result)


def many_clauses(service):
    public = StandardsService(owner=service.owner, scope="public", public_write=True)
    request = current(external_model=True)
    request.pages = request.pages[:1]
    request.pages[0].text = "\n".join(f"# {index} 合成条款\n合成正文 {index}。" for index in range(1, 13))
    publish(public, request)
    return public


def test_no_controller_cannot_silently_omit_unreachable_candidates(service):
    many_clauses(service)
    tool = next(item for item in standalone_tools("audit") if item.name == "search_public_standards")
    result = asyncio.run(tool.ainvoke({"search_request": {"standard_number": "SYNTHETIC-IE", "limit": 20, "strategy": "keyword"}}))
    assert result["count"] == 12 and result["returned_count"] == 6
    assert result["pagination_status"] == "unavailable"
    assert result["pagination_reason"] == "run_state_unavailable"


@pytest.mark.parametrize("read_number", ["7", "6"])
def test_linked_catalog_and_exact_clause_share_one_paginated_standard_assignment(ndt, service, read_number):
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.tools import StructuredTool
    from test_ndt_execution_plan import accepted_delivery
    from test_ndt_review_20260917 import CaptureModel

    from app.ndt.delivery_goals import UserGoal, bind_dispatch, standard_candidate_group
    from app.ndt.kb.search_results import complete_candidate_references
    from app.ndt.orchestrator.graph import build_ndt_orchestrator

    many_clauses(service)
    catalog = "仅在公共知识库中列出 SYNTHETIC-IE-2026 的全部候选条款编号与标题。"
    original = "并单独从已取齐的候选中读取第7条原文，给出页码。"
    goals = (UserGoal("g1", catalog, "standard", output="answer", operation="read", constraints={"library": "public"}),
             UserGoal("g2", original, "standard", output="answer", operation="read", depends_on=("g1",),
                      constraints={"library": "public", "location": ["page"]}))
    group = standard_candidate_group(goals)
    assert group and group.clause.standard == "SYNTHETIC-IE-2026"
    with pytest.raises(ValueError, match="execution plan"):
        bind_dispatch(goals, {"operation": "delegate", "expert": "ndt-standards-expert", "task": original,
                              "user_goal_ids": ["g2"]}, routed=True)
    with pytest.raises(ValueError, match="execution plan"):
        bind_dispatch(goals, {"operation": "delegate", "expert": "ndt-standards-expert", "task": catalog + original,
                              "user_goal_ids": ["g1", "g2"], "allow_web": True}, routed=True)
    assert standard_candidate_group([goals[0], UserGoal("g2", "从私人知识库读取第7条原文。", "standard",
        output="standard_evidence", operation="read", depends_on=("g1",), constraints={"library": "private"})]) is None

    async def run():
        control = await controller(ndt)
        toolset = {tool.name: tool for tool in ndt.knowledge_tools()}
        search = toolset[group.search_tool]
        read_tool = toolset[group.read_tool]
        seen = []

        async def execute(action: dict):
            seen.append(action)
            assert action["user_goal_ids"] == ["g1", "g2"] and action["expert"] == "ndt-standards-expert"
            assert "goal_id=g1" in action["task"] and "next_cursor" in action["task"]
            with search_scope(control):
                first = await invoke(search, "project", {"standard_number": "SYNTHETIC-IE", "edition": "2026", "goal_id": "g1", "limit": 20})
                second = await invoke(search, "project", {"cursor": first["next_cursor"]})
                assert second["next_cursor"] is None
                selected = next(row["reference"] for row in first["results"] + second["results"] if row["metadata"]["number"] == read_number)
                evidence = (await read_tool.ainvoke({"reference": selected}))["data"]
            audit = await ndt.trace()
            actions = [{"operation": row["operation"], "state": row["state"], "output_refs": row["references"]}
                       for row in audit if row["operation"] in {group.search_tool, group.read_tool}]
            packet = accepted_delivery("共12条候选。合成正文 7。")
            packet["delegation_receipt"].update(expert="ndt-standards-expert", actions=actions)
            receipt = packet["delegation_receipt"]
            assert len(complete_candidate_references(receipt, group)) == 12
            incomplete = [action for action in actions if (action["output_refs"].get("standard_candidate_page") or {}).get("page_index") != 1]
            assert not complete_candidate_references({**receipt, "actions": incomplete}, group)
            second_audit = next(action for action in actions if action not in incomplete)
            refs = second_audit["output_refs"]
            undersized = {**second_audit, "output_refs": {**refs, "evidence": refs["evidence"][:-1]}}
            other_page = {**second_audit, "output_refs": {**refs, "standard_candidate_page": {**refs["standard_candidate_page"], "page_index": 2}}}
            assert not complete_candidate_references({**receipt, "actions": [*incomplete, undersized, other_page]}, group)
            packet["knowledge_evidence"] = {"status": "available", "sources": [evidence]}
            return {"state": "succeeded", "data": packet}

        routes = [{"role": "outcome", "task": goal.text, "need": "standard", "output": goal.output, "operation": "read",
                   "outcome_basis": "这一项是用户所需的独立结果。", "constraints": goal.constraints,
                   **({"depends_on": [1]} if goal.depends_on else {})} for goal in goals]
        route = AIMessage(content="", tool_calls=[{"id": "worker", "name": "route_request", "args": {"mode": "delegate", "goals": routes}}])
        review = AIMessage(content="", tool_calls=[{"id": "review", "name": "submit_delivery", "args": {"kind": "professional",
            "goal_results": [{"goal_id": "g1", "answer": "共12条候选。", "source_call_ids": ["worker"]},
                             {"goal_id": "g2", "answer": "合成正文 7。", "source_call_ids": ["worker"]}]}}])
        graph = build_ndt_orchestrator(model=CaptureModel(responses=[route, review, review]),
            tools=[StructuredTool.from_function(coroutine=execute, name="ndt_action", description="Execute validated work")],
            operations=ndt, project_intake=True)
        delivered = (await graph.ainvoke({"messages": [HumanMessage(content=catalog + original)]}))["messages"][-1]
        assert len(seen) == 1
        result = delivered.additional_kwargs["ndt_delivery"]["goals"]
        assert result[0]["status"] == "completed" and "共12条候选" in result[0]["answer"]
        if read_number == "7":
            assert result[1]["status"] == "completed" and "合成正文 7。" in result[1]["answer"] and "第 1 页" in result[1]["answer"]
        else:
            assert result[1]["status"] == "gap" and "未取得" in result[1]["answer"]

    asyncio.run(run())


def test_unconfigured_and_healthy_empty_sources_remain_distinct(migrated, monkeypatch):
    request = StandardsLookup(query="zzzz absent audit phrase", strategy="keyword")
    healthy = project_standard_search_result(standard_search(migrated.owner, migrated.scope, request))
    monkeypatch.delenv("NDT_STANDARDS_CORPUS_SHA256")
    unavailable = project_standard_search_result(standard_search(migrated.owner, migrated.scope, request))
    assert healthy["count"] == unavailable["count"] == 0
    assert healthy["source_statuses"]["corpus"] == {"status": "empty", "strategy": "keyword"}
    assert unavailable["source_statuses"]["corpus"] == {"status": "not_configured", "strategy": "unavailable"}
    assert project_standard_search_result(healthy) == healthy


@pytest.mark.parametrize("entry", ["project", "standalone"])
def test_finite_candidates_survive_checkpoint_restore_and_duplicate_page(ndt, service, entry):
    many_clauses(service)

    async def run():
        control = await controller(ndt)
        tool = search_tool(ndt, entry)
        with search_scope(control):
            first = await invoke(tool, entry, {"standard_number": "SYNTHETIC-IE", "limit": 20, "strategy": "keyword"})
        assert first["count"] == first["finite_result_count"] == 12
        assert first["returned_count"] == 6 and first["next_cursor"]
        saved = await control.store.snapshot()
        manifest = saved["runtime"]["standard_searches"][first["query_id"]]
        assert all("content" not in card for card in manifest["cards"])
        assert all(len(item["content"]) == 64 for item in manifest["snapshots"])
        assert len(json.dumps(manifest, ensure_ascii=False).encode()) <= 64000
        restored = await controller(ndt, saved=saved["runtime"])
        with search_scope(restored):
            second = await invoke(search_tool(ndt, entry), entry, {"cursor": first["next_cursor"]})
            repeated = await invoke(search_tool(ndt, entry), entry, {"cursor": first["next_cursor"]})
        assert second == repeated
        assert second["returned_count"] == 6 and second["next_cursor"] is None
        refs = [json.dumps(row["reference"], sort_keys=True) for page in (first, second) for row in page["results"]]
        assert len(set(refs)) == 12
        assert all("content" not in row for page in (first, second) for row in page["results"])
        assert all(len(json.dumps(page, ensure_ascii=False).encode()) <= 8192 for page in (first, second))
        assert not restored.state.get("knowledge_reads")
        if entry == "project":
            assert ndt.standard_search_calls == 1

    asyncio.run(run())


@pytest.mark.parametrize("entry", ["project", "standalone"])
@pytest.mark.parametrize("change", ["revision", "license", "phase", "run", "account", "thread", "project", "manifest", "lost_state"])
def test_pages_fail_closed_when_scope_sources_or_snapshot_changes(ndt, service, entry, change):
    public = many_clauses(service)

    async def run():
        control = await controller(ndt)
        tool = search_tool(ndt, entry)
        with search_scope(control):
            first = await invoke(tool, entry, {"standard_number": "SYNTHETIC-IE", "limit": 20, "strategy": "keyword"})
        phase = "worker-a"
        if change == "revision":
            state = public.store.state()
            public.store.activate(state["active"], expected_version=state["revision"], key="audit-reactivate")
        elif change == "license":
            from app.ndt.kb.schemas import StandardLicense
            standard_id = public.catalog()["versions"][0]["standard_id"]
            public.update_license(standard_id, StandardLicense(authorization_source="revoked"), expected_version=public.store.state()["revision"], key="revoke")
        elif change == "phase":
            phase = "worker-b"
        elif change == "run":
            control = await controller(ndt, saved=control.state, run_id="different-run")
        elif change in {"account", "thread", "project"}:
            setattr(control.store, {"account": "owner", "thread": "thread_id", "project": "project_id"}[change], "different-scope")
        elif change == "manifest":
            control.state["standard_searches"][first["query_id"]]["cards"][0]["preview"] = "changed"
        else:
            control.state.pop("standard_searches")
        with search_scope(control, phase):
            result = await invoke(tool, entry, {"cursor": first["next_cursor"]})
        assert result["status"] == "blocked"
        assert result["reason"] in {"search_sources_changed", "search_cursor_unavailable", "search_cursor_scope_mismatch"}
        assert not result.get("results")

    asyncio.run(run())


def test_cursor_cannot_be_combined_with_new_query_filters():
    from pydantic import ValidationError

    from app.ndt.kb.schemas import StandardSearchPage

    with pytest.raises(ValidationError):
        StandardSearchPage.model_validate({"cursor": "a" * 32 + ":" + "b" * 64 + ":1", "query": "changed"})


def test_multisource_order_and_references_are_frozen_before_paging(ndt, service, monkeypatch):
    from test_ndt_library import activate, build, request
    from test_ndt_library_audit_fixes import standard

    from app.ndt.kb import service as standard_service
    from app.ndt.kb.library import LibraryService

    many_clauses(service)
    monkeypatch.setattr("app.ndt.kb.library.get_paths", standard_service.get_paths)
    # Keep the existing fixture's actual public library root; both providers
    # are searched by standard_search and merged with its shared ranking.
    library = LibraryService(service.owner, "public")
    body = request(library, "\n".join(f"# {i} 合成条款\n普通库合成正文{i}。" for i in range(1, 9)),
                   document_type="standard", standard=standard())
    activate(library, build(library, body))

    async def run():
        control = await controller(ndt)
        query = {"standard_number": "SYNTHETIC-IE", "limit": 20, "strategy": "keyword"}
        expected = standard_search(ndt.owner, "public", StandardsLookup(**query))["results"]
        assert {row["reference"]["schema_version"] for row in expected} == {"ndt-evidence-v1", "ndt-library-v2"}
        actual = []
        with search_scope(control):
            page = await invoke(search_tool(ndt, "standalone"), "standalone", query)
            while True:
                actual.extend(row["reference"] for row in page["results"])
                if page.get("next_cursor") is None:
                    break
                page = await invoke(search_tool(ndt, "standalone"), "standalone", {"cursor": page["next_cursor"]})
        assert actual == [row["reference"] for row in expected]

    asyncio.run(run())


def test_real_approval_middleware_restores_candidate_pages_without_new_recall(ndt, service):
    from langchain_core.messages import AIMessage, ToolMessage
    from langgraph.prebuilt.tool_node import ToolCallRequest

    from app.ndt.approvals import ApprovalMiddleware
    from app.ndt.json_utils import canonical_json_hash
    from app.ndt.kb.handoff import knowledge_search_stop

    many_clauses(service)

    async def run():
        control = await controller(ndt)
        tool = search_tool(ndt, "standalone")
        read_tool = next(item for item in standalone_tools(ndt.thread_id) if item.name == "read_public_standard")
        worker = await control.child(key="standard-reader", assignment="核对合成标准", tools=[tool.name, read_tool.name])
        worker.info["budget_goal_ids"] = ["g1"]

        async def call_through_middleware(control, worker, identifier, query=None, reference=None):
            called_tool = read_tool if reference else tool
            args = {"reference": reference} if reference else {"search_request": query}
            call = {"id": identifier, "name": called_tool.name, "args": args, "type": "tool_call"}
            request = ToolCallRequest(tool_call=call, tool=called_tool,
                state={"messages": [AIMessage(content="", tool_calls=[call])]}, runtime=SimpleNamespace(context={}))

            async def handler(request):
                assert current_search_scope.get() == (control, worker.phase_id)
                return await called_tool.ainvoke(request.tool_call)

            result = await ApprovalMiddleware(control, child=worker).awrap_tool_call(request, handler)
            assert isinstance(result, ToolMessage) and result.status != "error"
            assert current_search_scope.get() is None
            return json.loads(result.content)

        first = await call_through_middleware(control, worker, "query", {"standard_number": "SYNTHETIC-IE", "limit": 20, "strategy": "keyword"})
        await call_through_middleware(control, worker, "second-query", {"standard_number": "SYNTHETIC-ABSENT", "strategy": "keyword"})
        saved = await control.store.snapshot()
        restored = await controller(ndt, saved=saved["runtime"])
        worker = await restored.child(key="standard-reader", assignment="核对合成标准", tools=[tool.name, read_tool.name])
        followup = {"standard_number": "SYNTHETIC-IE", "query": "合成正文", "strategy": "keyword"}
        next_call = {"id": "followup", "name": tool.name, "args": {"search_request": followup}}
        revision = worker.info["knowledge_queries"]["query"]["source_revision"]
        assert knowledge_search_stop(worker.info, next_call, round_id="next", source_revision=revision)
        second = await call_through_middleware(restored, worker, "page", {"cursor": first["next_cursor"]})
        assert second["next_cursor"] is None and second["returned_count"] == 6
        original_query = worker.info["knowledge_queries"]["query"]
        assert original_query["query_id"] == first["query_id"] and original_query["goal_id"] == "g1"
        assert canonical_json_hash(second["results"][0]["reference"]) in original_query["candidates"]
        assert len(worker.info["knowledge_queries"]) == 2
        assert not worker.info.get("knowledge_reads")
        assert worker.info["tool_calls"] == 3  # Paging is still a real logical tool call.
        assert knowledge_search_stop(worker.info, next_call, round_id="next", source_revision=revision)
        await call_through_middleware(restored, worker, "read-page-two", reference=second["results"][0]["reference"])
        assert knowledge_search_stop(worker.info, next_call, round_id="next", source_revision=revision) is None
        assert (await call_through_middleware(restored, worker, "followup", followup))["returned_count"] > 0
        assert len(worker.info["knowledge_queries"]) == 3 and len(worker.info["knowledge_reads"]) == 1
        assert worker.info["tool_calls"] == 5
        assert restored.auto_approve_tools is False and not await restored.store.list()

    asyncio.run(run())


def test_candidate_manifests_remain_bounded_and_report_capacity(ndt, service, monkeypatch):
    from app.ndt.kb import search_results

    many_clauses(service)
    monkeypatch.setattr(search_results, "MAX_SEARCH_MANIFESTS", 1)

    async def run():
        control = await controller(ndt)
        tool = search_tool(ndt, "standalone")
        query = {"standard_number": "SYNTHETIC-IE", "limit": 20, "strategy": "keyword"}
        with search_scope(control):
            first = await invoke(tool, "standalone", query)
            full = await invoke(tool, "standalone", query)
            next_page = await invoke(tool, "standalone", {"cursor": first["next_cursor"]})
        assert full["pagination_reason"] == "search_manifest_limit"
        assert len(control.state["standard_searches"]) == 1
        assert next_page["returned_count"] == 6

    asyncio.run(run())
