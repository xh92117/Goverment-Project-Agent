"""A shared public page can supply independent proof for several user goals."""

import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ValidationError
from test_ndt_agent_review import tool_call
from test_ndt_execution_plan import accepted_delivery
from test_ndt_goal_contract import dispatch, review, route
from test_ndt_review_20260917 import CaptureModel

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.delivery_goals import UserGoal, bind_dispatch
from app.ndt.integrations import search_scoped_web_tools
from app.ndt.research import ResearchMiddleware, ResearchRun
from deerflow.config.subagents_config import ResearchBudgetConfig

GOALS = {"g1": "核对征集通知的提交截止日期", "g2": "核对该通知要求的样本数"}
URL = "https://example.org/notices/call"
DATE = "Submissions close on 30 June at noon."
COUNT = "Each submission requires three samples."
BODY = COUNT + "\n" + "条目说明。" * 800 + "\n" + DATE


def start(run, goal="g2", actor="reader"):
    return run.begin(research_id=None, binding=("owner", "thread", "project", actor),
                     goals=[GOALS[goal]], assignment=GOALS[goal], limits={"web_search": 4, "web_fetch": 2})


def fact(goal, key, quote, statement):
    return {"goal_id": goal, "evidence_id": key, "quote": quote, "statement": statement,
            "source_kind": "document", "support_level": "body", "reason": "发布方的通知正文逐字给出该字段。"}


def decision():
    return {"claim_index": 0, "verdict": "supported", "statement": "每份提交三个样本。", "reason": "该条给出数量。",
            "source_kind": "document", "support_level": "body"}


def malformed_review(raw='{"reviews":[{"goal_evidence":[]}}', finish="tool_calls"):
    return AIMessage(content="未经核实的旧草稿", response_metadata={"finish_reason": finish},
        invalid_tool_calls=[{"id": "invalid", "name": "research_review", "args": raw, "error": "invalid JSON"}],
        additional_kwargs={"tool_calls": [{"id": "invalid", "function": {"name": "research_review", "arguments": raw}}]})


class ReviewModel(CaptureModel):
    def _generate(self, messages, *args, **kwargs):
        if any(m.name == "user_goal_evidence" for m in messages):
            assert self.bound_names == ["research_review"]
        return super()._generate(messages, *args, **kwargs)


@pytest.mark.parametrize("worker_picked_claim", [True, False])
@pytest.mark.parametrize(("premature_delivery", "review_error"), [
    (True, None), (False, None), (False, "json"), (False, "schema"),
    (False, "bad_quote"), (False, "failed_correction"), (False, "redispatch"),
    (False, "partial_schema"), (False, "conflict"), (False, "bad_gap"),
])
def test_failed_order_is_not_reissued_and_another_order_can_answer_both_goals(worker_picked_claim, premature_delivery, review_error):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        key = hashlib.sha256((URL + hashlib.sha256(BODY.encode()).hexdigest()).encode()).hexdigest()[:24]
        calls = []

        async def execute(action: dict):
            goal, = action["user_goal_ids"]
            calls.append(goal)
            batch = start(run, goal)
            claims = []
            if goal == "g2":
                assert batch.source(URL, BODY) == key
                if worker_picked_claim:
                    claims = [{"goal_id": "g1", "evidence_id": key, "quote": COUNT}]
            else:
                batch.task.searches.append({"status": "failed"})
            await batch.progress_tool().ainvoke({"outcome": "complete" if claims else "blocked", "summary": "交回资料",
                "claims": claims, "gaps": [] if claims else [GOALS[goal]]})
            batch.close()
            return {"state": "succeeded", "data": {**accepted_delivery("工单摘要"), "research": batch.result("")}}

        first = dispatch(GOALS["g1"], "g1", "failed")
        repeat = dispatch(GOALS["g1"], "g1", "repeat")
        repeat["args"]["action"]["role"] = "另一个检索员"
        second = dispatch(GOALS["g2"], "g2", "read")
        check = {"decisions": [decision()] if worker_picked_claim else [],
                 "goal_evidence": [fact("g1", key, DATE, "截止日期为六月三十日中午。"), fact("g2", key, COUNT, "每份提交三个样本。")]}
        check_message = tool_call("research_review", check, "check")
        submissions = [check_message]
        if review_error == "json":
            submissions.insert(0, malformed_review())
        elif review_error == "schema":
            submissions.insert(0, tool_call("research_review", {"reviews": {"bad": "未经核实的旧草稿"}}, "invalid"))
        elif review_error == "bad_quote":
            check_message.tool_calls[0]["args"]["goal_evidence"][0]["quote"] = DATE + COUNT
            submissions = [malformed_review(), check_message, tool_call("research_review",
                {"decisions": [], "goal_gaps": {"g1": "未取得可接受的截止日期引文。"}}, "gap")]
        elif review_error in {"partial_schema", "conflict", "bad_gap"}:
            args = check_message.tool_calls[0]["args"]
            if review_error == "partial_schema":
                args["goal_evidence"][0]["untrusted-field"] = "未经核实的旧草稿"
            elif review_error == "conflict":
                args["goal_gaps"] = {"g1": "缺少引文"}
            else:
                args["goal_gaps"] = {"g1": []}
            submissions.append(tool_call("research_review", {"decisions": [],
                "goal_evidence": [fact("g1", key, DATE, "截止日期为六月三十日中午。")]}, "repair-g1"))
        elif review_error in {"failed_correction", "redispatch"}:
            # Save the second goal, then exhaust the format retry while the first goal is still pending.
            check_message.tool_calls[0]["args"]["goal_evidence"].pop(0)
            last = malformed_review() if review_error == "failed_correction" else AIMessage(content="", tool_calls=[repeat])
            submissions.extend([malformed_review(), last])
        close_early = review(*[{"goal_id": gid, "status": "gap"} for gid in GOALS])
        model = ReviewModel(responses=[route(*GOALS.values(), need="public_source"), AIMessage(content="", tool_calls=[first]),
            *([close_early] if premature_delivery else []),
            AIMessage(content="", tool_calls=[repeat, second]), *submissions,
            review({"goal_id": "g1", "status": "gap"}, {"goal_id": "g2", "answer": "没有依据的额外断言", "source_call_ids": ["read"]})])
        tool = StructuredTool.from_function(coroutine=execute, name="ndt_action", description="Process a research assignment")
        graph = create_agent(model, tools=[tool], middleware=[ResearchMiddleware(run, lead=True),
                             FormalDraftDelegationMiddleware(run, web_search_enabled=True)])
        messages = (await graph.ainvoke({"messages": [HumanMessage(content="；".join(GOALS.values()))]}))["messages"]
        rows = messages[-1].additional_kwargs["ndt_delivery"]["goals"]
        assert calls == ["g1", "g2"]
        partial = review_error in {"bad_quote", "failed_correction", "redispatch"}
        if partial:
            assert rows[0]["status"] == "gap" and not rows[0]["source_call_ids"] and DATE not in rows[0]["answer"]
        else:
            assert rows[0]["status"] == "completed" and rows[0]["source_call_ids"] == ["read"]
            assert DATE in rows[0]["answer"] and COUNT not in rows[0]["answer"] and URL in rows[0]["answer"]
        assert rows[1]["status"] == "completed" and rows[1]["source_call_ids"] == ["read"] and URL in rows[1]["answer"]
        assert COUNT in rows[1]["answer"] and DATE not in rows[1]["answer"]
        assert "额外断言" not in messages[-1].text
        assert any(m.name == "user_goal_evidence" and DATE in m.text for sent in model.captured for m in sent)
        assert any(isinstance(m, ToolMessage) and m.tool_call_id == "check" and "recorded" in m.text for m in messages)
        if review_error:
            previews = [m.text for sent in model.captured for m in sent if m.name == "user_goal_evidence"]
            assert len(previews) == (3 if partial else 2)
            latest, previous = (json.loads(text.split("\n", 1)[1]) for text in (previews[-1], previews[-2]))
            assert latest["documents"] == previous["documents"]
            assert set(latest["user_goals"]) == ({"g1"} if review_error in {"partial_schema", "conflict", "bad_gap", "bad_quote",
                                                                            "failed_correction", "redispatch"} else GOALS.keys())
            assert not any(isinstance(m, ToolMessage) and m.tool_call_id == "invalid" for m in messages)
            assert all("未经核实的旧草稿" not in m.text and not getattr(m, "invalid_tool_calls", []) for m in messages)
            if review_error == "bad_quote":
                receipt = next(m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == "check")
                assert json.loads(receipt.text)["rejected_goal_evidence"][0]["goal_id"] == "g1"
            if review_error in {"partial_schema", "conflict", "bad_gap"}:
                issue = json.loads(next(m.text for m in messages if isinstance(m, ToolMessage)
                                        and m.tool_call_id == "check"))["rejected_goal_evidence"][0]
                assert issue["goal_id"] == "g1" and "untrusted-field" not in json.dumps(issue)
                context = [m.text for sent in model.captured for m in sent if m.name == "research_review_context"][-1]
                assert '"pending_user_goals": ["g1"]' in context and issue["reason"] in context
                correction = [sent for sent in model.captured if any(m.name == "user_goal_evidence" for m in sent)][-1]
                assert not any(isinstance(m, ToolMessage) and m.tool_call_id == "check" for m in correction)
                assert "untrusted-field" not in str(correction)
    asyncio.run(exercise())


@pytest.mark.parametrize("invalid", ["other_goal", "foreign_id", "spliced", "short", "header", "withdrawn", "changed", "listing", "rejected", "unbound"])
def test_shared_evidence_keeps_source_and_semantic_checks(invalid):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch = start(run)
        title = "The reader supplied this page title"
        key = batch.source(URL, f"Title: {title}\n\nMarkdown Content:\n{BODY}")
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "已读", "claims": [
            {"goal_id": "g1", "evidence_id": key, "quote": COUNT}]})
        batch.close()
        ref = batch.result("")
        if invalid != "unbound":
            run.goal_review_handoff(ref, "turn", GOALS, ["g2"])
        if invalid == "withdrawn":
            start(run, actor="peer").withdraw_source(URL)
        if invalid == "changed":
            start(run, actor="peer").source(URL, "A revised notice replaces both fields.")
        d = decision()
        if invalid == "listing":
            d.update(source_kind="listing", support_level="metadata")
        if invalid == "rejected":
            d.update(verdict="unsupported", statement="")
        f = fact("outside" if invalid == "other_goal" else "g1", "foreign" if invalid == "foreign_id" else key,
                 {"spliced": DATE + COUNT, "short": "noon", "header": title, "rejected": COUNT}.get(invalid, DATE), "所求日期。")
        response = await run.review_tool().ainvoke({"reviews": [{"research_id": ref["research_id"], "batch": 1,
            "decisions": [d], "goal_evidence": [f]}]})
        if invalid in {"withdrawn", "unbound"}:
            assert response["status"] == "rejected" and batch.task.review is None
        else:
            assert response["rejected_goal_evidence"][0]["goal_id"] == f["goal_id"]
            assert batch.task.review["goal_evidence"] == []
            assert not any(item["goal_id"] == "g1" for item in run.goal_review_handoff(ref, "turn", GOALS, ["g2"])[1])
    asyncio.run(exercise())


def test_persisted_goal_facts_are_bound_to_turn_version_and_goal():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch = start(run)
        key = batch.source(URL, BODY)
        await batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "无已选引文", "gaps": [GOALS["g2"]]})
        batch.close()
        ref = batch.result("")
        run.goal_review_handoff(ref, "turn", GOALS, ["g2"])
        await run.review_tool().ainvoke({"reviews": [{"research_id": ref["research_id"], "batch": 1, "decisions": [],
            "goal_evidence": [fact("g1", key, DATE, "截止日期为六月三十日中午。")]}]})
        restored = ResearchRun.restore(run.config, run.export_state())
        def facts(turn):
            return restored.goal_review_handoff(ref, turn, GOALS, ["g2"])[1]
        assert [f["goal_id"] for f in facts("turn")] == ["g1"] and not facts("other-turn")
        start(restored, actor="peer").withdraw_source(URL)
        assert not facts("turn")
    asyncio.run(exercise())


def test_review_wire_and_execution_bind_the_same_receipt_and_reject_wrong_field_locations():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch = start(run)
        key = batch.source(URL, BODY)
        await batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "交回正文", "gaps": [GOALS["g2"]]})
        batch.close()
        ref = batch.result("")
        run.goal_review_handoff(ref, "turn", GOALS, ["g2"])
        binding = (ref["research_id"], ref["batch"])
        ids = {"research_id": binding[0], "batch": binding[1]}
        page = {"evidence_id": key, "offset": 0}
        request = ModelRequest(model=ReviewModel(responses=[]), tools=[run.review_tool()], messages=[],
                               state={"messages": []}, runtime=SimpleNamespace(context={}))
        for receipt in (set(), {("foreign", 1)}, {(binding[0], 2)}):
            assert run.bind_review_request(request, receipt) == (request, None)
        bound, identity = run.bind_review_request(request, {binding})
        assert identity == binding and [t.name for t in bound.tools] == ["research_review"]
        explicit, compact = request.tools[0], bound.tools[0]
        for tool, valid, invalid in [
            (explicit, [{"reviews": [{**ids, "decisions": []}]}, {"read_source": {**ids, **page}}],
             [{}, {"reviews": []}, {"reviews": [{**ids, "decisions": []}], "goal_evidence": []},
              {"reviews": [{**ids, "decisions": []}], "read_source": {**ids, **page}}]),
            (compact, [{"decisions": []}, {"read_source": page}],
             [{}, {"research_id": "foreign", "decisions": []}, {"reviews": [{**ids, "decisions": []}]},
              {"decisions": [], "read_source": page}, {"read_source": {**page, **ids}}]),
        ]:
            schema = convert_to_openai_tool(tool)["function"]["parameters"]
            assert schema["additionalProperties"] is False
            validator = Draft202012Validator(schema)
            assert all(validator.is_valid(v) for v in valid)
            for v in invalid:
                assert not validator.is_valid(v)
                with pytest.raises(ValidationError):
                    await tool.ainvoke(v)
            assert (await tool.ainvoke(valid[1]))["body"] == BODY
        assert (await compact.ainvoke({"read_source": {**page, "evidence_id": "foreign"}}))["status"] == "rejected"
        other = start(run, actor="peer")
        other.source(URL, BODY)
        await other.progress_tool().ainvoke({"outcome": "blocked", "summary": "交回正文", "gaps": [GOALS["g1"]]})
        other.close()
        other_ref = other.result("")
        run.goal_review_handoff(other_ref, "turn", GOALS, ["g1"])
        assert run.bind_review_request(request, {binding, (other_ref["research_id"], 1)}) == (request, None)
        assert (await compact.ainvoke({"decisions": [], "goal_gaps": dict(GOALS)}))["status"] == "recorded"
        assert (await compact.ainvoke({"decisions": []}))["status"] == "rejected"
        assert other.task.review is None and run.used == {"web_fetch": 0, "web_search": 0}
    asyncio.run(exercise())


@pytest.mark.parametrize(("raw", "finish", "accepted"), [
    ('{"decisions":[]}}', "tool_calls", True),
    (json.dumps({"decisions": [decision()]}, ensure_ascii=False)[:-2] + "}", "tool_calls", True),
    ('{"decisions":[}', "tool_calls", False),
    ('{"decisions":[]', "length", False),
    ('{"decisions":[]}}', "length", False),
    ('{"decisions":[], "goal_gaps":{"g1":"field } [ ]"}} }', "tool_calls", True),
    ('{"decisions":[]} {"another":1}', "tool_calls", False),
    ('{"decisions":[]}}}', "tool_calls", False),
    ('{"decisions":[], "decisions":[]}}', "tool_calls", False),
    ('{"decisions":[], "goal_evidence":[{"goal_id":"g1"} }', "tool_calls", False),
    ('{"decisions":[], "quote":"broken}', "tool_calls", False),
    ('{"read_source":{"evidence_id":"key","offset":0}} trailing text', "tool_calls", False),
])
def test_recover_only_a_complete_review_with_one_unambiguous_terminal_delimiter(raw, finish, accepted):
    run = ResearchRun(ResearchBudgetConfig())
    response = run.review_submission_failure(malformed_review(raw, finish), ("server", 2))
    assert not response.invalid_tool_calls and response.content == "" and not response.additional_kwargs
    if accepted:
        batch, = response.tool_calls[0]["args"]["reviews"]
        assert batch["research_id"] == "server" and batch["batch"] == 2
        assert response.tool_calls[0]["id"] == "invalid" and run.review_retry_message_id is None
    else:
        assert run.is_review_retry(response) and not response.tool_calls


def test_syntax_or_schema_feedback_survives_restore_and_only_permits_one_resubmission():
    for message, expected in [
        (malformed_review('{"decisions":?}'), "第 14 个字符"),
        (tool_call("research_review", {"reviews": [{"decisions": [], "batch": 1, "research_id": "r"}],
                                       "goal_evidence": [], "private key name": "private value"}, "invalid"), "goal_evidence"),
    ]:
        run = ResearchRun(ResearchBudgetConfig())
        signal = run.review_submission_failure(message)
        assert run.is_review_retry(signal) and expected in run.review_retry_hint and "private" not in run.review_retry_hint
        restored = ResearchRun.restore(run.config, run.export_state())
        assert restored.review_retry_hint == run.review_retry_hint and restored.is_review_retry(signal)
        closed = restored.review_submission_failure(message)
        assert not closed.tool_calls and not restored.is_review_retry(closed)
        assert restored.used == {"web_search": 0, "web_fetch": 0}


def test_conflicting_goal_cannot_reappear_from_its_worker_claim_when_correction_fails():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch = start(run)
        key = batch.source(URL, BODY)
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "已核对数量", "claims": [
            {"goal_id": "g1", "evidence_id": key, "quote": COUNT}]})
        batch.close()
        ref = batch.result("")
        run.goal_review_handoff(ref, "turn", GOALS, ["g2"])
        binding = (ref["research_id"], ref["batch"])
        result = await run.review_tool(binding).ainvoke({"decisions": [decision()], "goal_gaps": {"g2": "缺少原文"},
            "goal_evidence": [fact("g1", key, DATE, "六月三十日中午截止。"), fact("g2", key, COUNT, "每份提交三个样本。")]})
        assert result["rejected_goal_evidence"][0]["reason"] == "choose_evidence_or_gap"
        assert run.pending_reviews()[0]["pending_user_goals"] == ["g2"]
        request = ModelRequest(model=ReviewModel(responses=[]), tools=[run.review_tool()], messages=[])
        bound, _ = run.bind_review_request(request, {binding}, GOALS)
        wire = Draft202012Validator(convert_to_openai_tool(bound.tools[0])["function"]["parameters"])
        assert wire.is_valid({"decisions": [], "goal_gaps": {"g2": "缺少原文"}})
        assert not wire.is_valid({"decisions": [], "goal_gaps": {"g1": "上次已经登记"}})
        assert not wire.is_valid({"decisions": [], "goal_evidence": [fact("g1", key, DATE, "已经完成的目标")]})
        restored = ResearchRun.restore(run.config, run.export_state())
        assert [f["goal_id"] for f in restored.goal_review_handoff(ref, "turn", GOALS, ["g2"])[1]] == ["g1"]
        result = await restored.review_tool(binding).ainvoke({"decisions": [],
            "goal_evidence": [fact("g2", key, DATE + COUNT, "每份提交三个样本。")]})
        assert result["rejected_goal_evidence"] and not restored.pending_reviews()
        assert [f["goal_id"] for f in restored.goal_review_handoff(ref, "turn", GOALS, ["g2"])[1]] == ["g1"]
    asyncio.run(exercise())


@pytest.mark.parametrize("reference", ["current", "other_page", "absent_index", "unsupported", "metadata", "source_scope", "withdrawn"])
def test_reference_to_a_reviewed_worker_excerpt_still_uses_the_original_body_checks(reference):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch = start(run)
        key = batch.source(URL, BODY)
        other = batch.source(URL + "/index", "Other page that did not contain the quantity.")
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "已读", "claims": [
            {"goal_id": "g1", "evidence_id": key, "quote": COUNT}]})
        batch.close()
        ref = batch.result("")
        run.goal_review_handoff(ref, "turn", GOALS, ["g2"])
        verdict = decision()
        if reference == "unsupported":
            verdict.update(verdict="unsupported", statement="")
        elif reference == "metadata":
            verdict.update(source_kind="listing", support_level="metadata")
        elif reference == "source_scope":
            verdict["contribution"] = "source_scope"
        tool = run.review_tool((ref["research_id"], 1))
        draft = fact("g2", key, COUNT + " joined to unrelated words.", "每份提交三个样本。")
        first = await tool.ainvoke({"decisions": [verdict], "goal_evidence": [draft], "goal_gaps": {"g1": "未判断"}})
        issue, = first["rejected_goal_evidence"]
        if reference in {"current", "other_page", "absent_index", "withdrawn"}:
            assert issue["available_claim_excerpts"] == {0: COUNT}
        if reference == "withdrawn":
            start(run, actor="peer").withdraw_source(URL)
        result = await tool.ainvoke({"decisions": [], "goal_evidence": [{**draft, "evidence_id": other if reference == "other_page" else key,
                                                                         "quote": 1 if reference == "absent_index" else 0}]})
        _, facts = run.goal_review_handoff(ref, "turn", GOALS, ["g2"])
        if reference == "current":
            item, = facts
            assert (item["goal_id"], item["quote"], item["content_hash"]) == ("g2", COUNT, hashlib.sha256(BODY.encode()).hexdigest())
        else:
            assert result["rejected_goal_evidence"] and not facts
        assert not run.pending_reviews() and run.used == {"web_search": 0, "web_fetch": 0}
    asyncio.run(exercise())


@pytest.mark.parametrize("correction", ["supported", "gap", "omitted"])
def test_omitted_goal_gets_one_evidence_only_review_and_keeps_the_accepted_sibling(correction):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch = start(run)
        key = batch.source(URL, BODY)
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "数量已核对", "claims": [
            {"goal_id": "g1", "evidence_id": key, "quote": COUNT}]})
        batch.close()
        ref = batch.result("")
        run.goal_review_handoff(ref, "turn", GOALS, ["g2"])
        rid = ref["research_id"]
        await run.review_tool().ainvoke({"reviews": [{"research_id": rid, "batch": 1, "decisions": [decision()]}]})
        assert run.pending_reviews()[0]["pending_user_goals"] == ["g1"]
        pages, facts = run.goal_review_handoff(ref, "turn", GOALS, ["g2"])
        assert DATE in pages[0]["content"] and [f["goal_id"] for f in facts] == ["g2"]
        extra = {"goal_evidence": [fact("g1", key, DATE, "六月三十日中午截止。")]} if correction == "supported" else (
            {"goal_gaps": {"g1": "未能核对日期"}} if correction == "gap" else {})
        await run.review_tool().ainvoke({"reviews": [{"research_id": rid, "batch": 1, "decisions": [], **extra}]})
        assert not run.pending_reviews()
        assert {f["goal_id"] for f in run.goal_review_handoff(ref, "turn", GOALS, ["g2"])[1]} == (
            GOALS.keys() if correction == "supported" else {"g2"})
        assert run.used == {"web_search": 0, "web_fetch": 0}
    asyncio.run(exercise())


def test_legacy_grouped_receipt_does_not_broadcast_an_unmapped_claim():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        combined = "；".join(GOALS.values())
        batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"), goals=[], assignment=combined,
                          limits={"web_fetch": 1})
        key = batch.source(URL, BODY)
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "样本数已核对", "claims": [
            {"goal_id": "g1", "evidence_id": key, "quote": COUNT}]})
        batch.close()
        ref = batch.result("")
        assert run.goal_review_handoff(ref, None, GOALS, list(GOALS)) == ([], [])
        await run.review_tool().ainvoke({"reviews": [{"research_id": ref["research_id"], "batch": 1, "decisions": [decision()]}]})
        assert run.reviewed_handoff(ref)[0] == "complete"
        assert run.goal_review_handoff(ref, None, GOALS, list(GOALS)) == ([], [])
    asyncio.run(exercise())


def test_lead_can_page_a_stored_body_without_web_calls_or_source_escalation():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch = start(run)
        body = ("资料" * 10000) + DATE
        key = batch.source(URL, body)
        await batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "须核对末页", "gaps": [GOALS["g1"]]})
        batch.close()
        ref = batch.result("")
        request = {"research_id": ref["research_id"], "batch": 1, "evidence_id": key, "offset": 12000}
        tool = run.review_tool()
        assert (await tool.ainvoke({"read_source": request}))["status"] == "rejected"
        run.goal_review_handoff(ref, "turn", GOALS, ["g2"])
        page = await tool.ainvoke({"read_source": request})
        assert page["body"] == body[12000:] and page["next_offset"] is None
        assert batch.task.review is None and run.used["web_fetch"] == 0
        assert (await tool.ainvoke({"read_source": {**request, "evidence_id": "foreign"}}))["status"] == "rejected"
        start(run, actor="peer").withdraw_source(URL)
        assert (await tool.ainvoke({"read_source": request}))["status"] == "rejected"
    asyncio.run(exercise())


def test_joint_job_preserves_each_public_question_and_excludes_private_context():
    goals = [UserGoal(k, v, "public_source") for k, v in GOALS.items()] + [UserGoal("g3", "项目内部批次", "project")]
    action = bind_dispatch(goals, {"operation": "delegate_temporary", "role": "检索员", "tools": ["web_fetch"],
        "task": "核验同一份通知", "user_goal_ids": ["g1", "g2"]}, routed=True)
    assert action["research_goals"] == list(GOALS.values())
    assert goals[-1].text not in action["task"] and bind_dispatch(goals, action, routed=True) == action


def test_failed_public_job_can_continue_with_a_new_step_but_not_restart_in_a_plan():
    goals = [UserGoal(k, v, "public_source") for k, v in GOALS.items()]
    failed = {"known": ({"g1"}, GOALS["g1"])}
    old = {"user_goal_ids": ["g1"], "task": GOALS["g1"], "tools": ["web_search"], "role": "另一位检索员"}
    plan = {"operation": "plan", "nodes": [{**old, "worker": "temporary", "node_id": "again"}]}
    with pytest.raises(ValueError, match="已有失败回执"):
        bind_dispatch(goals, plan, routed=True, failed_research=failed)
    new = {"operation": "delegate_temporary", **old, "research_id": "known", "task": "查阅发布者提供的备用目录"}
    accepted = bind_dispatch(goals, new, routed=True, continuations={"known": ["g1"]}, failed_research=failed)
    assert accepted["research_id"] == "known" and new["task"] in accepted["task"]
    with pytest.raises(ValueError, match="g2"):
        bind_dispatch(goals, new, routed=True, continuations={"known": ["g1"]}, failed_research=failed, untried_public={"g2"})


def test_provider_outage_is_shared_but_empty_results_and_alternative_engines_can_search():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        attempts = []
        def search(query: str, engines: str = "primary"):
            attempts.append((engines, query))
            if query == "fail":
                return {"status": "error", "code": "search_failed", "error_type": "TimeoutError", "results": []}
            return {"status": "no_results", "results": []}
        original = StructuredTool.from_function(search, name="web_search", description="Index")
        batches = [start(run, actor=actor) for actor in ("a", "b")]
        tools = [search_scoped_web_tools([original], research=b)[0] for b in batches]
        async def call(tool, query, engine="primary"):
            return json.loads(await tool.ainvoke({"query": query, "engines": engine}))
        await call(tools[0], "empty")
        await call(tools[0], "fail")
        assert (await call(tools[1], "rephrased"))["code"] == "provider_cooldown"
        await call(tools[1], "alternate", "backup")
        batches[0].task.searches[-1]["provider_failed_at"] -= 61
        await call(tools[1], "recovered")
        assert attempts == [("primary", "empty"), ("primary", "fail"), ("backup", "alternate"), ("primary", "recovered")]
        assert run.used["web_search"] == len(attempts)
    asyncio.run(exercise())
