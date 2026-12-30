"""Check actual lead graph dispatches and verified goal transitions."""

import asyncio
import json
from threading import RLock
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from test_ndt_execution_plan import accepted_delivery
from test_ndt_goal_contract import dispatch, route
from test_ndt_orchestrator_graph import route_request
from test_ndt_review_20260917 import CaptureModel

from app.ndt.agent import FormalDraftDelegationMiddleware, _confirmed_empty_standard_search
from app.ndt.delivery_goals import UserGoal, clause_goals
from app.ndt.integrations import WEB_TOOL_NAMES
from app.ndt.kb.handoff import knowledge_search_stop, record_knowledge_result
from app.ndt.kb.standard_context import project_standard_search_result
from deerflow.runtime.serialization import serialize_channel_values

GOALS = ("查询无损检测规范的记录精度", "核对检测规范的适用条件")
FIRST_SOURCE = "按规定记录精度。"
SECOND_SOURCE = "规定了现场照明条件。"


def _review(*rows, followup=None, id="review"):
    args = {"kind": "professional", "goal_results": list(rows)}
    if followup:
        args["lookup_followup"] = followup
    return AIMessage(content="", tool_calls=[{"id": id, "name": "ndt_delivery", "args": args}])


def _row(goal_id, source_call_id, answer=FIRST_SOURCE, status="completed"):
    return {"goal_id": goal_id, "answer": answer, "status": status, "source_call_ids": [source_call_id]}


def _handoff(text, anchor):
    data = accepted_delivery(text, actions=[{"state": "succeeded", "operation": operation}
        for operation in ("search_public_standards", "read_public_standard")])
    data["knowledge_evidence"] = {"status": "available", "sources": [
        {"content": text, "metadata": {"standard_number": "LAB-2025"}, "reference": {"anchor": anchor}},
    ]}
    return {"state": "succeeded", "data": data}


@pytest.mark.parametrize("condition, on_miss, expects_request", [
    ("如果没有收录这版这条，只说明没有找到。", "stop", False),
    ("若未检索到该条款，仅回复未找到。", "stop", False),
    ("引用说明“如果没有收录这版这条，只说明没有找到”。", "continue", True),
    ("", None, True),
])
def test_local_lookup_gap_respects_authored_terminal_response(condition, on_miss, expects_request):
    question = "仅查本地知识库，请给 GB/T 1234-2023 第8条的原文。" + condition

    def delegate(action: dict):
        data = accepted_delivery("这轮没有取得原文。", actions=[{"state": "succeeded", "operation": "search_public_standards"}])
        return {"state": "succeeded", "data": data}

    intake = route_request(question, "standard")
    if on_miss:
        intake.tool_calls[0]["args"]["goals"][0]["constraints"] = {"on_miss": on_miss}
    work = AIMessage(content="", tool_calls=[dispatch(question, "g1", "local")])
    graph = create_agent(CaptureModel(responses=[intake, work]), tools=[
        StructuredTool.from_function(delegate, name="ndt_action", description="Read standards")],
        middleware=[FormalDraftDelegationMiddleware(mode="qa", web_search_enabled=True)])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=question)]}))
    final = result["messages"][-1]
    assert "本轮未取得可核验原文" in final.text
    assert ("请提供" in final.text) is expects_request
    assert final.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "gap"


@pytest.mark.parametrize("edition,source_revision,sources,expected", [
    ("2023", "current", {"library": {"status": "empty"}, "legacy": {"status": "not_configured"}}, True),
    ("2022", "current", {"library": {"status": "empty"}}, False),
    ("2023", "stale", {"library": {"status": "empty"}}, False),
    ("2023", "current", {"library": {"status": "not_configured"}}, False),
    ("2023", "current", {"library": {"status": "empty"}, "corpus": {"status": "failed"}}, False),
])
def test_only_current_exact_healthy_empty_search_supports_not_found(monkeypatch, edition, source_revision, sources, expected):
    monkeypatch.setattr("app.ndt.kb.runtime.standard_search_revision", lambda owner, scope: "current")
    observation = {"budget_goal_ids": ["g1"]}
    goal = UserGoal(id="g1", text="只查公共知识库中的 GB/T 1234 2023版第8条。", need="standard",
                    constraints={"library": "public", "on_miss": "stop"})
    call = {"name": "search_public_standards", "id": "lookup", "args": {"search_request": {
        "standard_number": "GB/T 1234", "edition": edition, "clause_number": "8"}}}
    record_knowledge_result(observation, call, ToolMessage(content=json.dumps({"results": [], "source_statuses": sources}),
        tool_call_id="lookup"), source_revision=source_revision)
    control = SimpleNamespace(state_lock=RLock(), state={"children": {"worker": observation}}, store=SimpleNamespace(owner="owner"))
    clauses = clause_goals(goal.text)
    assert asyncio.run(_confirmed_empty_standard_search(control, {"worker"}, goal, clauses)) is expected


@pytest.mark.parametrize("extra", ["none", "typed", "raw"])
def test_sufficient_evidence_is_delivered_without_another_dispatch(extra):
    actions = []

    def delegate(action: dict):
        actions.append(action)
        return _handoff(FIRST_SOURCE, "first")

    proposal = {"goal_id": "g1", "source": "local", "gap": "补查其他候选", "query": "其他候选"}
    reviewed = _review(_row("g1", "first"), followup=proposal if extra == "typed" else None)
    work = AIMessage(content="", tool_calls=[dispatch(GOALS[0], "g1", "first")])
    responses = [work]
    if extra == "raw":
        responses.append(AIMessage(content="", tool_calls=[dispatch(GOALS[0], "g1", "unapproved")]))
    responses.append(reviewed)
    graph = create_agent(CaptureModel(responses=responses), tools=[
        StructuredTool.from_function(delegate, name="ndt_action", description="Read standards")],
        middleware=[FormalDraftDelegationMiddleware(mode="qa", web_search_enabled=True)])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=GOALS[0])]}))
    assert len(actions) == 1
    assert result["messages"][-1].text == FIRST_SOURCE


@pytest.mark.parametrize("stalled", [False, True])
def test_lookup_followup_is_bound_to_the_gap_and_preserves_completed_sibling(stalled):
    actions = []
    proposal = {"goal_id": "g2", "source": "local", "gap": "缺少照明条件", "query": "现场照明条件"}

    def delegate(action: dict):
        actions.append(action)
        if len(actions) <= 2 or stalled:
            return _handoff(FIRST_SOURCE, "first")
        return _handoff(SECOND_SOURCE, "second")

    class Lead(CaptureModel):
        def _generate(self, messages, *args, **kwargs):
            if len(actions) < 3:
                return super()._generate(messages, *args, **kwargs)
            followup = next(m for m in messages if isinstance(m, AIMessage) and m.additional_kwargs.get("ndt_lookup_followup"))
            source_id = followup.tool_calls[0]["id"]
            self.responses[-1] = (_review(_row("g2", "second", status="partial"), followup=proposal, id="again")
                                  if stalled else _review(_row("g2", source_id, SECOND_SOURCE), id="finish"))
            return super()._generate(messages, *args, **kwargs)

    first, second = GOALS
    model = Lead(responses=[
        route(first, second, need="standard"),
        AIMessage(content="", tool_calls=[dispatch(first, "g1", "first")]),
        AIMessage(content="", tool_calls=[dispatch(second, "g2", "second")]),
        _review(_row("g1", "first"), _row("g2", "second", status="partial"), followup=proposal),
        AIMessage(content="placeholder"),
    ])
    graph = create_agent(model, tools=[StructuredTool.from_function(delegate, name="ndt_action", description="Read standards")],
        middleware=[FormalDraftDelegationMiddleware(mode="qa", web_search_enabled=True)])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=f"1. {first}\n2. {second}")]}))
    assert [action["user_goal_ids"] for action in actions] == [["g1"], ["g2"], ["g2"]]
    assert "缺少照明条件" in actions[-1]["task"] and first not in actions[-1]["task"]
    assert actions[-1]["tools"] == ["read_public_standard", "search_public_standards"]
    rows = result["messages"][-1].additional_kwargs["ndt_delivery"]["goals"]
    assert rows[0]["answer"] == FIRST_SOURCE and rows[0]["status"] == "completed"
    assert rows[1]["status"] == ("partial" if stalled else "completed")
    assert ("仍待核验" in rows[1]["answer"]) is stalled
    marker = next(m for m in result["messages"] if isinstance(m, AIMessage) and m.additional_kwargs.get("ndt_lookup_followup"))
    assert "ndt_lookup_followup" not in str(serialize_channel_values({"messages": [marker]}))


@pytest.mark.parametrize("query,local_only,dispatched", [
    ("记录精度", False, True),
    ("私有记录", False, False),
    ("记录精度", True, False),
])
def test_public_continuation_only_sends_authored_scope(query, local_only, dispatched):
    actions = []

    def delegate(action: dict):
        actions.append(action)
        return _handoff(FIRST_SOURCE, "first")

    question = GOALS[0] + ("，只查本地知识库" if local_only else "")
    followup = {"goal_id": "g1", "source": "web", "gap": "属于私有材料的网页外不得传字段", "query": query}
    model = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[dispatch(question, "g1", "first")]),
        _review(_row("g1", "first", status="partial"), followup=followup),
        _review(_row("g1", "first", status="partial"), id="finish"),
    ])
    research = SimpleNamespace(can_continue_work=lambda: True, tasks={})
    graph = create_agent(model, tools=[StructuredTool.from_function(delegate, name="ndt_action", description="Read standards")],
        middleware=[FormalDraftDelegationMiddleware(mode="qa", web_search_enabled=True, research_run=research)])
    asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=question)]}))
    assert len(actions) == 1 + dispatched
    if dispatched:
        assert set(actions[-1]["tools"]) == WEB_TOOL_NAMES
        assert actions[-1]["task"].startswith(query + "\n")
        assert followup["gap"] not in actions[-1]["task"]


def test_new_previews_without_original_reads_do_not_reset_goal_progress():
    state = {"budget_goal_ids": ["g1"]}
    reference = {"scope": "public", "anchor": "first"}

    def search(number):
        return {"id": number, "name": "search_public_standards", "args": {
            "search_request": {"query": number, "standard_number": number}}}

    first, second, next_search = [search(f"LAB-{i}") for i in range(1, 4)]
    for call, ref in ((first, reference), (second, {"scope": "public", "anchor": "second"})):
        assert knowledge_search_stop(state, call, round_id=call["id"], source_revision="current") is None
        record_knowledge_result(state, call,
            ToolMessage(content=json.dumps({"results": [{"reference": ref}]}), tool_call_id=call["id"]),
            round_id=call["id"], source_revision="current")
    stopped = knowledge_search_stop(state, next_search, round_id="third", source_revision="current")
    assert "连续两轮" in stopped
    assert knowledge_search_stop(state, next_search, round_id="third", source_revision="new-index") is None
    read = {"id": "read", "name": "read_public_standard", "args": {"reference": reference}}
    record_knowledge_result(state, read, ToolMessage(content=json.dumps({"reference": reference, "content": "原文"}),
        tool_call_id="read"))
    assert knowledge_search_stop(state, next_search, round_id="third", source_revision="current") is None


def test_general_empty_refinements_allow_one_strategy_change_and_respect_source_scope():
    state = {"budget_goal_ids": ["g1"]}

    def search(index, *, scope="private", **filters):
        return {"id": str(index), "name": f"search_{scope}_knowledge", "args": {"search_request": {"query": str(index), **filters}}}

    def record(call, *, hits=(), revision="stable"):
        msg = ToolMessage(content=json.dumps({"results": hits}), tool_call_id=call["id"])
        record_knowledge_result(state, call, msg, round_id=call["id"], source_revision=revision)

    def stop(call, revision="stable"):
        return knowledge_search_stop(state, call, round_id=call["id"], source_revision=revision)

    record(search(0))
    assert stop(search(1)) is None
    record(search(1))
    assert stop(search(2))
    assert stop(search(2), "new-library") is None
    record(search(9), revision=None)
    assert stop({**search(9), "id": "different-round"}, None) is None
    assert stop(search(2, scope="public")) is None
    assert stop(search(2, document_type="reference")) is None
    assert stop(search(2, strategy="hybrid")) is None
    record(search(2, strategy="hybrid"))
    assert stop(search(3, strategy="keyword"))
    record(search(4), hits=[{"reference": {"anchor": "readable"}}])
    assert stop(search(5)) is None


def test_published_corpus_preview_declares_excerpt_only():
    data = {"results": [{"reference": {"anchor": "first"}, "content": "原文",
                         "metadata": {"source_kind": "migrated_standard_corpus"}}]}
    view = project_standard_search_result(data)
    assert view["results"][0]["read_mode"] == "excerpt_only"
    assert project_standard_search_result(view) == view


def test_unrelated_reads_only_allow_one_exploration_extension():
    state = {"budget_goal_ids": ["g1"]}
    for index in range(3):
        call = {"id": f"q{index}", "name": "search_public_standards", "args": {"search_request": {"query": f"query-{index}"}}}
        assert knowledge_search_stop(state, call, round_id=call["id"], source_revision="stable") is None
        ref = {"scope": "public", "anchor": str(index)}
        record_knowledge_result(state, call, ToolMessage(content=json.dumps({"results": [{"reference": ref}]}), tool_call_id=call["id"]),
                                round_id=call["id"], source_revision="stable")
        record_knowledge_result(state, {"id": f"r{index}", "name": "read_public_standard", "args": {"reference": ref}},
                                ToolMessage(content=json.dumps({"reference": ref, "content": "Unrelated background."}), tool_call_id=f"r{index}"))
    next_call = {"id": "next", "name": "search_public_standards", "args": {"search_request": {"query": "new keywords"}}}
    assert knowledge_search_stop(state, next_call, round_id="next", source_revision="stable")
    # A new worker handed an unresolved goal by the lead has its own bounded
    # exploration; this is not a lifetime cap on legitimate multistep research.
    assert knowledge_search_stop({"budget_goal_ids": ["g1"]}, next_call, round_id="next", source_revision="stable") is None


def test_multiple_goals_have_separate_search_progress_and_require_attribution():
    state = {"budget_goal_ids": ["g1", "g2"]}

    def query(index, goal=None):
        return {"id": f"q{index}", "name": "search_public_standards", "args": {"search_request": {
            "query": f"query-{index}", **({"goal_id": goal} if goal else {})}}}

    for index in range(2):
        call = query(index, "g1")
        record_knowledge_result(state, call, ToolMessage(content=json.dumps({"results": [{"reference": {"anchor": str(index)}}]}), tool_call_id=call["id"]),
                                round_id=call["id"], source_revision="stable")
    assert knowledge_search_stop(state, query(2, "g1"), round_id="third", source_revision="stable")
    assert knowledge_search_stop(state, query(2, "g2"), round_id="third", source_revision="stable") is None
    assert "goal_id" in knowledge_search_stop(state, query(2), round_id="third", source_revision="stable")
    assert "goal_id" in knowledge_search_stop(state, query(2, "g9"), round_id="third", source_revision="stable")


def test_candidate_pages_do_not_create_search_rounds_or_original_reads():
    from app.ndt.kb.handoff import knowledge_search_key

    call = {"id": "page", "name": "search_public_standards", "args": {"search_request": {"cursor": "saved-cursor"}}}
    state = {"budget_goal_ids": ["g1"]}
    assert knowledge_search_key(call) is None
    record_knowledge_result(state, call, ToolMessage(content=json.dumps({"results": [{"reference": {"anchor": "candidate"}}]}), tool_call_id="page"), round_id="page", source_revision="stable")
    assert not state.get("knowledge_queries") and not state.get("knowledge_reads")


def test_second_page_candidates_belong_to_the_original_goal_and_read_window():
    from app.ndt.json_utils import canonical_json_hash

    state = {"budget_goal_ids": ["g1", "g2"]}
    reference = {"scope": "public", "anchor": "second-page"}
    for index in range(2):
        call = {"id": f"q{index}", "name": "search_public_standards", "args": {"search_request": {"query": str(index), "goal_id": "g1"}}}
        record_knowledge_result(state, call, ToolMessage(content=json.dumps({"query_id": f"saved-{index}", "results": [{"reference": {"anchor": str(index)}}]}),
            tool_call_id=call["id"]), round_id=call["id"], source_revision="stable")
    next_call = {"id": "next", "name": "search_public_standards", "args": {"search_request": {"query": "next", "goal_id": "g1"}}}
    assert knowledge_search_stop(state, next_call, round_id="next", source_revision="stable")
    page = {"id": "page", "name": "search_public_standards", "args": {"search_request": {"cursor": "saved-0:hash:1"}}}
    record_knowledge_result(state, page, ToolMessage(content=json.dumps({"query_id": "saved-0", "results": [{"reference": reference}]}), tool_call_id="page"))
    assert canonical_json_hash(reference) in state["knowledge_queries"]["q0"]["candidates"]
    assert len(state["knowledge_queries"]) == 2 and not state.get("knowledge_reads")
    assert knowledge_search_stop(state, next_call, round_id="next", source_revision="stable")
    read = {"id": "read", "name": "read_public_standard", "args": {"reference": reference}}
    record_knowledge_result(state, read, ToolMessage(content=json.dumps({"reference": reference, "content": "原文"}), tool_call_id="read"))
    assert knowledge_search_stop(state, next_call, round_id="next", source_revision="stable") is None
