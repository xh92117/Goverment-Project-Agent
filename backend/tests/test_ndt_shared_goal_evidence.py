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
from app.ndt.delivery_goals import UserGoal, assess_request, bind_dispatch, shared_catalog_context
from app.ndt.integrations import search_scoped_web_tools
from app.ndt.orchestrator.protocols import IntakeRouteDecision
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


CATALOG_GOAL = "核对所选记录的名称和实施日期，附发布方详情页链接。"
CATALOG_TITLE = "Standard title: Specimen handling protocol."
CATALOG_DATE = "Effective date: 2031-04-01."
CATALOG_BODY = CATALOG_TITLE + "\n" + CATALOG_DATE + "\nStatus: active."
CATALOG_STATEMENTS = ["规程名称为 Specimen handling protocol。", "实施日期为 2031-04-01。"]


def catalog_decision(index=0, **changes):
    return {"claim_index": index, "verdict": "supported", "source_kind": "catalog_record",
            "support_level": "metadata", "statement": CATALOG_STATEMENTS[index], "reason": "已读详情页直接列出此字段。", **changes}


def catalog_fact(key, quote, goal="g1", **changes):
    return {**fact(goal, key, quote, "擅自追加：该标准现行且适用于所有工程。"),
            "source_kind": "catalog_record", "support_level": "metadata", **changes}


async def catalog_batch(run):
    batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
                      goals=[CATALOG_GOAL], assignment=CATALOG_GOAL, limits={"web_fetch": 1})
    key = batch.source(URL, CATALOG_BODY)
    await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "目录字段已读", "claims": [
        {"goal_id": "g1", "evidence_id": key, "quote": quote} for quote in (CATALOG_TITLE, CATALOG_DATE)]})
    batch.close()
    return batch, key


@pytest.mark.parametrize("literal", [False, True])
@pytest.mark.parametrize("standard_lookup", [False, True])
@pytest.mark.parametrize("selected_count", [1, 2])
def test_reviewed_catalog_fields_keep_their_narrow_verdict_through_goal_handoff_and_restore(literal, standard_lookup, selected_count):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch, key = await catalog_batch(run)
        ref = batch.result("")
        goals = {"g1": CATALOG_GOAL}
        run.goal_review_handoff(ref, "turn", goals, ["g1"], standard_lookup=standard_lookup)
        result = await run.review_tool((ref["research_id"], 1)).ainvoke({
            "decisions": [catalog_decision(i) for i in range(2)],
            "goal_evidence": [catalog_fact(key, quote if literal else i) for i, quote in enumerate((CATALOG_TITLE, CATALOG_DATE)[:selected_count])]})
        assert result["status"] == "recorded" and not result.get("rejected_goal_evidence")
        restored = ResearchRun.restore(run.config, run.export_state())
        _, facts = restored.goal_review_handoff(ref, "turn", goals, ["g1"], standard_lookup=standard_lookup)
        assert [f["statement"] for f in facts] == CATALOG_STATEMENTS
        assert [f["quote"] for f in facts] == [CATALOG_TITLE, CATALOG_DATE]
        assert all(f["source_kind"] == "catalog_record" and f["support_level"] == "metadata" for f in facts)
        assert all(f["status"] == ("partial" if standard_lookup else "completed") for f in facts)
        assert "所有工程" not in json.dumps(facts, ensure_ascii=False)
    asyncio.run(exercise())


@pytest.mark.parametrize("invalid", ["listing", "source_scope", "unsupported", "limited", "other_goal", "other_page",
                                     "unreviewed_quote", "absent_index", "body_upgrade"])
def test_catalog_goal_evidence_cannot_upgrade_unreviewed_or_unrelated_material(invalid):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch, key = await catalog_batch(run)
        ref = batch.result("")
        goals = {"g1": CATALOG_GOAL, "g2": "判断该规程能否用于本工程。"}
        run.goal_review_handoff(ref, "turn", goals, ["g1"])
        changes = {"listing": {"source_kind": "listing"}, "source_scope": {"contribution": "source_scope"},
                   "unsupported": {"verdict": "unsupported", "statement": ""}}.get(invalid, {})
        claim = catalog_fact("foreign" if invalid == "other_page" else key,
                             "Status: active." if invalid == "unreviewed_quote" else 3 if invalid == "absent_index" else 0,
                             goal="g2" if invalid == "other_goal" else "g1")
        if invalid == "body_upgrade":
            claim.update(source_kind="document", support_level="body")
        result = await run.review_tool((ref["research_id"], 1)).ainvoke({
            "decisions": [catalog_decision(i, **changes) for i in range(2)], "goal_evidence": [claim],
            **({"result_limits": {"g1": 0}} if invalid == "limited" else {})})
        assert result["rejected_goal_evidence"]
        assert batch.task.review["goal_evidence"] == []
        assert not [f for f in run.goal_review_handoff(ref, "turn", goals, ["g1"])[1] if f["goal_id"] == claim["goal_id"]]
    asyncio.run(exercise())


@pytest.mark.parametrize("changed", [False, True])
def test_catalog_goal_facts_stop_at_withdrawn_or_replaced_sources(changed):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch, key = await catalog_batch(run)
        ref = batch.result("")
        goals = {"g1": CATALOG_GOAL}
        run.goal_review_handoff(ref, "turn", goals, ["g1"])
        await run.review_tool((ref["research_id"], 1)).ainvoke({"decisions": [catalog_decision(i) for i in range(2)],
            "goal_evidence": [catalog_fact(key, 0)]})
        restored = ResearchRun.restore(run.config, run.export_state())
        peer = start(restored, actor="peer")
        if changed:
            peer.source(URL, "This record was replaced; consult the revised publication.")
        else:
            peer.withdraw_source(URL)
        assert not restored.goal_review_handoff(ref, "turn", goals, ["g1"])[1]
    asyncio.run(exercise())


def test_catalog_metadata_reuse_does_not_complete_a_missing_required_field():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
                          goals=[CATALOG_GOAL], assignment=CATALOG_GOAL, limits={"web_fetch": 1})
        key = batch.source(URL, CATALOG_TITLE)
        await batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "仅核对名称", "claims": [
            {"goal_id": "g1", "evidence_id": key, "quote": CATALOG_TITLE}], "gaps": ["实施日期尚无依据。"]})
        batch.close()
        ref, goals = batch.result(""), {"g1": CATALOG_GOAL}
        run.goal_review_handoff(ref, "turn", goals, ["g1"])
        result = await run.review_tool((ref["research_id"], 1)).ainvoke({"decisions": [catalog_decision()],
            "goal_evidence": [catalog_fact(key, 0)]})
        assert result["status"] == "recorded" and not result.get("rejected_goal_evidence")
        assert not batch.task.fully_supported()
        restored = ResearchRun.restore(run.config, run.export_state())
        fact, = restored.goal_review_handoff(ref, "turn", goals, ["g1"])[1]
        assert fact["statement"] == CATALOG_STATEMENTS[0] and fact["status"] == "partial"
        assert restored.delivery_evidence()[0]["gaps"] == ["实施日期尚无依据。"]
    asyncio.run(exercise())


@pytest.mark.parametrize("variant,allowed", [
    ("official_detail", True), ("inherited_source", True), ("auxiliary_url", True), ("announcement", False),
    ("wrong_edition", False), ("other_official_page", False), ("unidentified_record", False),
    ("generic_official_link", True), ("optional_detail", True), ("source_mention", True), ("direct_url", True),
])
@pytest.mark.parametrize("explicit_fact", [True, False])
def test_required_national_standard_detail_is_enforced_for_explicit_and_fallback_evidence(variant, allowed, explicit_fact):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        identifier = "SYN 101-2035"
        field = f"核实 {identifier} 的实施日期"
        detail = "https://std.samr.gov.cn/gb/search/gbDetailed?id=fixture"
        announcement = "https://std.sacinfo.org.cn/gnoc/queryInfo?id=fixture"
        url = detail if variant in {"official_detail", "inherited_source", "auxiliary_url", "wrong_edition",
                                   "other_official_page", "unidentified_record"} else announcement
        goal = "请用国家标准官方详情页" + field
        if variant == "inherited_source":
            goal = f"实施日期\n共同主体或来源：{identifier}\n交付要求（source）：只用国家标准官方详情页"
        elif variant == "auxiliary_url":
            goal += f"\n交付要求（citation）：可参考检索入口 {announcement}"
        elif variant == "other_official_page":
            goal += f"\n交付要求（source）：只用这一页 {detail.replace('fixture', 'specified')}"
        elif variant == "generic_official_link":
            goal = field + "，附官方链接"
        elif variant == "optional_detail":
            goal = field + "，不要求使用国家标准官方详情页"
        elif variant == "source_mention":
            goal = field + "，补充说明国家标准官方详情页的名称"
        elif variant == "direct_url":
            goal = f"只读这份公告 {announcement}，{field}"
        code = "SYN 101-2034" if variant == "wrong_edition" else identifier
        date = "实施日期 2035-07-01"
        content = f"标准号：{code}\n{date}" if variant != "unidentified_record" else date
        batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
                          goals=[goal.splitlines()[0]], assignment=goal, limits={"web_fetch": 1})
        key = batch.source(url, content)
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "实施日期已读",
            "claims": [{"goal_id": "g1", "evidence_id": key, "quote": date}]})
        batch.close()
        ref, goals = batch.result(""), {"g2": goal}
        run.goal_review_handoff(ref, "turn", goals, ["g2"])
        result = await run.review_tool((ref["research_id"], 1)).ainvoke({
            "decisions": [catalog_decision(statement="实施日期为 2035-07-01。")],
            **({"goal_evidence": [catalog_fact(key, 0, goal="g2")]} if explicit_fact else {})})
        assert result["status"] == "recorded"
        restored = ResearchRun.restore(run.config, run.export_state())
        gaps = {}
        _, facts = restored.goal_review_handoff(ref, "turn", goals, ["g2"], reviewed_gaps=gaps)
        assert bool(restored.delivery_evidence()[0]["supported"]) is allowed
        assert restored.missing_source_links("") == ([url] if allowed else [])
        state, _ = restored.reviewed_handoff(ref)
        if allowed:
            row, = facts
            assert row["status"] == "completed" and row["url"] == url
            assert state == "complete" and not gaps and not result.get("rejected_goal_evidence")
        else:
            assert not facts and state == "partial" and "国家标准官方详情页" in gaps["g2"]
            if explicit_fact:
                rejection, = result["rejected_goal_evidence"]
                assert rejection["reason"] == "required_official_detail_missing"
    asyncio.run(exercise())


@pytest.mark.parametrize("explicit_fact", [True, False])
def test_restored_announcement_cannot_bypass_a_saved_official_detail_goal(explicit_fact):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        goal = "核实 SYN 101-2035 的实施日期"
        requested = f"请从国家标准官方详情页{goal}"
        date = "实施日期 2035-07-01"
        batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
                          goals=[goal], assignment=goal, limits={"web_fetch": 1})
        key = batch.source("https://std.sacinfo.org.cn/gnoc/queryInfo?id=fixture", f"标准号 SYN 101-2035\n{date}")
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "实施日期已读",
            "claims": [{"goal_id": "g1", "evidence_id": key, "quote": date}]})
        batch.close()
        ref = batch.result("")
        run.goal_review_handoff(ref, "turn", {"g1": goal}, ["g1"])
        await run.review_tool((ref["research_id"], 1)).ainvoke({"decisions": [catalog_decision()],
            **({"goal_evidence": [catalog_fact(key, 0)]} if explicit_fact else {})})
        assert run.reviewed_handoff(ref)[0] == "complete"
        checkpoint = run.export_state()
        checkpoint["tasks"][ref["research_id"]]["goal_review_scope"]["goals"]["g1"] = requested
        restored = ResearchRun.restore(run.config, checkpoint)
        gaps = {}
        _, facts = restored.goal_review_handoff(ref, "turn", {"g1": requested}, ["g1"], reviewed_gaps=gaps)
        assert not facts and restored.reviewed_handoff(ref)[0] == "partial"
        assert restored.missing_source_links("") == [] and "国家标准官方详情页" in gaps["g1"]
    asyncio.run(exercise())


def test_required_detail_does_not_disqualify_the_same_announcement_for_an_independent_goal():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        goals = {"g1": "从国家标准官方详情页核对 SYN 101-2035 的实施日期", "g2": "另核对公告记录的实施日期"}
        date, url = "实施日期 2035-07-01", "https://std.sacinfo.org.cn/gnoc/queryInfo?id=fixture"
        batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
                          goals=list(goals.values()), assignment="；".join(goals.values()), limits={"web_fetch": 1})
        key = batch.source(url, f"标准号 SYN 101-2035\n{date}")
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "已读公告",
            "claims": [{"goal_id": gid, "evidence_id": key, "quote": date} for gid in goals]})
        batch.close()
        ref = batch.result("")
        run.goal_review_handoff(ref, "turn", goals, list(goals))
        result = await run.review_tool((ref["research_id"], 1)).ainvoke({
            "decisions": [catalog_decision(i, statement="公告给出的实施日期为 2035-07-01。") for i in range(2)],
            "goal_evidence": [catalog_fact(key, i, goal=gid) for i, gid in enumerate(goals)]})
        assert not result.get("pending_goal_ids")
        assert [(r["goal_id"], r["reason"]) for r in result["rejected_goal_evidence"]] == [("g1", "required_official_detail_missing")]
        gaps = {}
        _, facts = run.goal_review_handoff(ref, "turn", goals, list(goals), reviewed_gaps=gaps)
        assert [(f["goal_id"], f["url"], f["status"]) for f in facts] == [("g2", url, "completed")]
        assert set(gaps) == {"g1"} and "国家标准官方详情页" in gaps["g1"]
    asyncio.run(exercise())


@pytest.mark.parametrize("available", ["both", "markdown", "unreviewed_date", "third_party", "other_record",
                                    "another_requested_page", "clause_required", "explicit_gap", "samr_heading",
                                    "samr_markdown_heading", "samr_unquoted_heading", "samr_other_title", "samr_related_title",
                                    "samr_other_version", "samr_third_party", "samr_incomplete_date",
                                    "only_date", "only_date_wrong_edition"])
def test_coordinated_catalog_fields_complete_after_interrupted_worker_only_with_full_official_proof(available):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        goal = "联网核对 SYN 101-2035 的标准名称和实施日期"
        only_date = available.startswith("only_date")
        if only_date:
            goal = "只核实 SYN 101-2035 的实施日期\n交付要求（source）：附国家标准官网原文和链接"
        if available == "markdown":
            goal = "请通过国家标准官方详情页核实 SYN 101-2035 的中文名称与实施日期"
        if available == "clause_required":
            goal += "及第 7 条原文"
        title = "中文标准名称:示例材料表面检查规程"
        date = "发布日期 2035-02-01 实施日期 2035-07-01"
        url = "https://std.samr.gov.cn/gb/search/gbDetailed?id=fixture"
        if available == "third_party":
            url = URL
        if available == "another_requested_page":
            goal += "\n来源须为 https://std.samr.gov.cn/gb/search/gbDetailed?id=specified"
        identifier = {"other_record": "SYN 102-2035", "only_date_wrong_edition": "SYN 101-2034"}.get(available, "SYN 101-2035")
        source = f"标准号: {identifier}\n{title}\n{date}"
        if available == "markdown":
            title = "| **中文标准名称** | 示范材料的表面检查规程 |"
            date = "| **实施日期** | 2035-07-01 |"
            source = f"| **标准号** | {identifier} |\n{title}\n{date}"
        if available.startswith("samr_"):
            title_heading = "示例材料及焊接接头表面检查规程"
            english = "Surface inspection protocol for specimen materials"
            badge = "国家标准 推荐性 现行"
            related = "示例设备的表面清洁规程"
            if available == "samr_markdown_heading":
                title = title_heading
                heading = f"#### {title_heading}\n\n##### {english}"
            else:
                title = f"{title_heading} {english} {badge}"
                heading = f"{title_heading}\n\n{english}"
            record_title = related if available == "samr_other_title" else title_heading
            identifier = "SYN 101-2034" if available == "samr_other_version" else identifier
            url = URL if available == "samr_third_party" else url
            date = "实施日期 2035-07" if available == "samr_incomplete_date" else date
            source = (f"国家标准 - 全国标准信息公共服务平台\n{heading}\n\n{badge}\n\n国家标准《{record_title}》 由相关委员会归口。"
                      f"\n基础信息\n标准号\n{identifier}\n{date}\n相近标准\n{related}")
            if available == "samr_unquoted_heading":
                title = f"{badge} 国家标准《"
            if available == "samr_related_title":
                title = f"相近标准 {related}"
        assignment = (goal.split("\n", 1)[0] + "\n用户补充：附国家标准官网原文和链接") if only_date else goal
        batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
                          goals=[assignment], assignment=assignment, limits={"web_fetch": 1})
        key = batch.source(url, source)
        excerpts = [date] if only_date else [title] if available == "unreviewed_date" else [title, date]
        if available == "explicit_gap":
            await batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "目录交接", "gaps": ["需要第二方正式确认"],
                "claims": [{"goal_id": "g1", "evidence_id": key, "quote": text} for text in excerpts]})
        else:
            errors = [{"goal_id": "g1", "evidence_id": key, "quote": "无效引文"}]
            for _ in range(2):
                await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "目录字段已读",
                    "claims": [{"goal_id": "g1", "evidence_id": key, "quote": text} for text in excerpts] + errors})
            assert batch.stop_reason == "invalid_progress"
        batch.close()
        ref, goals = batch.result(""), {"g1": goal}
        fields = ["implementation_date"] if only_date else ["title", "implementation_date"]
        run.goal_review_handoff(ref, "turn", goals, ["g1"], standard_lookup=available == "clause_required",
                                catalog_fields={"g1": fields})
        result = await run.review_tool((ref["research_id"], 1)).ainvoke({
            "decisions": [catalog_decision(i) for i in range(len(excerpts))], "goal_evidence": [catalog_fact(key, 0)]})
        assert result["status"] == "recorded" and not result.get("rejected_goal_evidence")
        restored = ResearchRun.restore(run.config, run.export_state())
        _, facts = restored.goal_review_handoff(ref, "turn", goals, ["g1"])
        assert [row["quote"] for row in facts] == excerpts
        expected = {"completed"} if available in {"both", "markdown", "samr_heading", "samr_markdown_heading", "only_date"} else {"partial"}
        assert {row["status"] for row in facts} == expected
        if only_date:
            assert batch.task.report["gaps"] == [assignment]
            assert result["delivery"][0]["gaps"] == ([] if available == "only_date" else [assignment])
            assert restored.delivery_evidence()[0]["gaps"] == result["delivery"][0]["gaps"]
    asyncio.run(exercise())


@pytest.mark.parametrize("field", ["和实施日期", "实施日期"])
def test_coordinated_catalog_field_inherits_the_unique_public_record_identifier(field):
    identifier = "SYN 101-2035"
    first = f"联网核对 {identifier} 的名称"
    question = first + "和实施日期"

    def catalog_route(task, context=""):
        # Whichever span includes the conjunction, the complete request must be covered.
        title_task = question.removesuffix(task) if context else first
        return IntakeRouteDecision.model_validate({"mode": "delegate", "goals": [
            {"role": "outcome", "task": title_task, "need": "public_source", "operation": "read", "output": "answer",
             "constraints": {"catalog_fields": ["title"]}, "outcome_basis": "核实标准名称"},
            {"role": "outcome", "task": task, "need": "public_source", "operation": "read", "output": "answer",
             "constraints": {"catalog_fields": ["implementation_date"]}, "source_context": context,
             "outcome_basis": "核实实施日期"}]}).goals

    goals = assess_request(question, catalog_route(field, identifier))
    assert goals[1].source_context == identifier and goals[1].text == field
    assert identifier in shared_catalog_context(goals)
    bound = bind_dispatch(goals, dispatch(field, "g2", "date")["args"]["action"], routed=True)
    assert identifier in bound["task"] and bound["user_goal_ids"] == ["g2"]
    separate = assess_request(first + "。另核实实施日期", catalog_route("另核实实施日期"))
    assert separate[1].source_context == ""
    assert shared_catalog_context(separate) is None
    with pytest.raises(ValueError, match="source_context"):
        assess_request(question, catalog_route(field, "SYN 102-2035"))


@pytest.mark.parametrize("enriched_title", [False, True])
def test_shared_catalog_review_binds_excerpts_to_leading_goals_not_repeated_source_context(enriched_title):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        title_goal = "请用国家标准官方详情页核实 SYN 101-2035 的中文名称"
        date_goal = "和实施日期"
        url = "https://std.samr.gov.cn/gb/search/gbDetailed?id=fixture"
        title, date = "中文标准名称 示例材料表面检查规程", "实施日期 2035-07-01"
        batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
                          goals=[title_goal, date_goal], assignment=title_goal + date_goal, limits={"web_fetch": 1})
        key = batch.source(url, f"标准号 SYN 101-2035\n{title}\n{date}")
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "已读两个目录字段",
            "claims": [{"goal_id": gid, "evidence_id": key, "quote": quote}
                       for gid, quote in (("g1", title), ("g2", date))]})
        batch.close()
        ref = batch.result("")
        goals = {"g1": title_goal + ("\n交付要求（citation）：附原文" if enriched_title else ""),
                 "g2": f"{date_goal}\n共同主体或来源：{title_goal}\n交付要求（source）：用国家标准官方详情页"}
        assigned = ["g2", "g1"]
        run.goal_review_handoff(ref, "turn", goals, assigned, catalog_fields={"g1": ["title"], "g2": ["implementation_date"]})
        result = await run.review_tool((ref["research_id"], 1)).ainvoke({
            "decisions": [catalog_decision(i, statement=quote) for i, quote in enumerate((title, date))],
            "goal_evidence": [catalog_fact(key, 0, goal="g1"), catalog_fact(key, date, goal="g2"),
                              catalog_fact(key, 0, goal="g2"), catalog_fact(key, date, goal="g1")]})
        assert result["status"] == "recorded"
        assert [(r["goal_id"], r["reason"]) for r in result["rejected_goal_evidence"]] == [
            ("g2", "unknown_reviewed_excerpt"), ("g1", "unknown_reviewed_excerpt")]
        restored = ResearchRun.restore(run.config, run.export_state())
        _, facts = restored.goal_review_handoff(ref, "turn", goals, assigned)
        assert [(f["goal_id"], f["quote"], f["url"], f["status"]) for f in facts] == [
            ("g1", title, url, "completed"), ("g2", date, url, "completed")]
        assert batch.task.parent_goals("g1", {"g1": title_goal, "g2": f"{title_goal}\n另有要求"}, assigned) == assigned
        assert batch.task.parent_goals("g1", {"g1": f"请另外{title_goal}", "g2": date_goal}, assigned) == ["g1"]
    asyncio.run(exercise())


@pytest.mark.parametrize("field,variant,expected", [
    ("实施日期", "exact", "completed"), ("和实施日期", "exact", "completed"),
    ("实施日期", "wrong_record", None), ("实施日期", "missing_subject", "partial"),
    ("实施日期", "other_field", "partial"), ("实施日期", "substantive_gap", "partial"),
])
def test_reviewed_split_catalog_field_can_settle_only_the_work_order_placeholder(field, variant, expected):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        identifier = "SYN 101-2035"
        worker_goal = f"{field}\n用户补充：用国家标准官方详情页"
        parent_goal = f"{field}\n交付要求（source）：用国家标准官方详情页"
        if variant != "missing_subject":
            worker_goal += f"\n仅用于识别所指来源的用户原文：{identifier}"
            parent_goal += f"\n共同主体或来源：{identifier}"
        batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
                          goals=[worker_goal], assignment=worker_goal, limits={"web_fetch": 1})
        quote = f"{'发布日期' if variant == 'other_field' else '实施日期'} 2035-07-01"
        url = "https://std.samr.gov.cn/gb/search/gbDetailed?id=fixture"
        code = "SYN 101-2034" if variant == "wrong_record" else identifier
        key = batch.source(url, f"标准号：{code}\n{quote}")
        await batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "已从详情页读取字段",
            "claims": [{"goal_id": "g1", "evidence_id": key, "quote": quote}],
            "gaps": ["需要第二方正式确认" if variant == "substantive_gap" else worker_goal]})
        batch.close()
        ref, goals = batch.result(""), {"g2": parent_goal}
        run.goal_review_handoff(ref, "turn", goals, ["g2"], catalog_fields={"g2": ["implementation_date"]})
        await run.review_tool((ref["research_id"], 1)).ainvoke({
            "decisions": [catalog_decision(statement=f"详情页列出{quote}。")],
            "goal_evidence": [catalog_fact(key, 0, goal="g2")]})
        restored = ResearchRun.restore(run.config, run.export_state())
        gaps = {}
        _, facts = restored.goal_review_handoff(ref, "turn", goals, ["g2"], reviewed_gaps=gaps)
        if expected:
            assert [(fact["status"], fact["quote"], fact["url"]) for fact in facts] == [(expected, quote, url)]
        else:
            assert not facts and "国家标准官方详情页" in gaps["g2"]
    asyncio.run(exercise())


@pytest.mark.parametrize("table_route", ["absent", "requirement", "outcome"])
def test_independent_catalog_goal_completes_and_body_goal_retains_reviewed_gap(table_route):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        targets = {"g1": "核实示例规程的实施日期", "g2": "核实该规程全文第九节原文"}
        table_requirement = "用同一张两行表格展示两项结果，各行附来源链接和原文引文"
        question = "；".join(targets.values())
        parts = [{"role": "outcome", "task": task, "need": "public_source", "output": "answer", "operation": "read",
                  "outcome_basis": "核实指定规程的独立字段或正文。"} for task in targets.values()]
        if table_route != "absent":
            question += "；" + table_requirement
            for part in parts:
                part["constraints"] = {"table": "shared"}
            # Bind the shared format once or attach it explicitly to each outcome.
            for owners in ([[1, 2]] if table_route == "requirement" else [[1], [2]]):
                parts.append({"role": "output_requirement", "task": table_requirement, "for_goals": owners})
        routed = tool_call("route_request", {"mode": "delegate", "goals": parts}, "route")
        gap = "指定详情页仅提供目录信息，未提供第九节正文。"
        key = hashlib.sha256((URL + hashlib.sha256(CATALOG_DATE.encode()).hexdigest()).encode()).hexdigest()[:24]

        async def execute(action: dict):
            assert action["user_goal_ids"] == list(targets)
            batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
                goals=list(targets.values()), assignment=question, limits={"web_fetch": 1})
            assert batch.source(URL, CATALOG_DATE) == key
            await batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "仅读到目录", "gaps": [targets["g2"]],
                "claims": [{"goal_id": "g1", "evidence_id": key, "quote": CATALOG_DATE}]})
            batch.close()
            return {"state": "succeeded", "data": {**accepted_delivery("目录交接"), "research": batch.result("")}}

        work = dispatch("；".join(targets.values()), "g1", "read")
        work["args"]["action"].update(user_goal_ids=list(targets), tools=["web_fetch"])
        scope = StructuredTool.from_function(coroutine=execute, name="ndt_action", description="Read the requested record")
        model = ReviewModel(responses=[routed, AIMessage(content="", tool_calls=[work]),
            tool_call("research_review", {"decisions": [catalog_decision(statement=CATALOG_STATEMENTS[1])],
                                           "goal_evidence": [catalog_fact(key, 0)], "goal_gaps": {"g2": gap}}, "check"),
            review({"goal_id": "g1", "answer": "日期已核实", "source_call_ids": ["read"]}, {"goal_id": "g2", "status": "gap"})])
        graph = create_agent(model, tools=[scope], middleware=[ResearchMiddleware(run, lead=True),
                             FormalDraftDelegationMiddleware(run, web_search_enabled=True)])
        final = (await graph.ainvoke({"messages": [HumanMessage(content=question, id="catalog-with-gap")]}))["messages"][-1]
        date, body = final.additional_kwargs["ndt_delivery"]["goals"]
        assert date["status"] == "completed" and CATALOG_DATE in date["answer"]
        assert body["status"] == "gap" and gap in body["answer"] and not body["source_call_ids"]
        if table_route != "absent":
            header, separator, verified_row, gap_row = final.text.splitlines()
            assert header == "| 项目 | 结果 |" and separator == "| --- | --- |"
            assert targets["g1"] in verified_row and CATALOG_DATE in verified_row and URL in verified_row
            assert targets["g2"] in gap_row and gap in gap_row and URL not in gap_row
        else:
            assert not final.text.startswith("| 项目 | 结果 |")
        task, = run.tasks.values()
        restored = ResearchRun.restore(run.config, run.export_state())
        reference = {"research_id": task.research_id, "batch": 1}
        gaps = {}
        for scope_key, receipt in (("other-scope", reference), (task.goal_review_scope["key"], {**reference, "batch": 2})):
            restored.goal_review_handoff(receipt, scope_key, targets, list(targets), reviewed_gaps=gaps)
            assert gaps == {}
    asyncio.run(exercise())


@pytest.mark.parametrize("categorized_as_body,availability_question", [(False, False), (True, False), (False, True)])
def test_catalog_access_notice_answers_availability_but_not_requested_section_original(categorized_as_body, availability_question):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        goal = "核实该页是否提供第九节首句原文" if availability_question else "核实第九节首句原文"
        targets = {"g1": "核实实施日期", "g2": goal}
        page = "https://std.samr.gov.cn/gb/search/gbDetailed?id=catalog"
        notice = "因版权限制，本平台不提供文本阅读服务。"
        batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
            goals=[targets["g2"]], assignment=targets["g2"], limits={"web_fetch": 1})
        key = batch.source(page, notice)
        await batch.progress_tool().ainvoke({"outcome": "complete" if availability_question else "blocked",
            "summary": "核查原文获取情况", "gaps": [] if availability_question else [goal],
            "claims": [{"goal_id": "g1", "evidence_id": key, "quote": notice}]})
        batch.close()
        ref = batch.result("")
        run.goal_review_handoff(ref, "turn", targets, ["g2"])
        kind, level = ("document", "body") if categorized_as_body else ("catalog_record", "metadata")
        result = await run.review_tool((ref["research_id"], 1)).ainvoke({
            "decisions": [catalog_decision(statement=notice) | {"source_kind": kind, "support_level": level}],
            "goal_evidence": [{**fact("g2", key, notice, notice), "source_kind": kind, "support_level": level}],
            "goal_gaps": {"g1": "这里使用了子任务内部编号。"}})
        assert result["status"] == "recorded"
        restored = ResearchRun.restore(run.config, run.export_state())
        gaps = {}
        pages, facts = restored.goal_review_handoff(ref, "turn", targets, ["g2"], reviewed_gaps=gaps)
        assert not pages
        if availability_question:
            assert not result.get("rejected_goal_evidence") and result["delivery"][0]["supported"]
            assert facts[0]["quote"] == notice and facts[0]["status"] == "completed" and not gaps
        else:
            assert result.get("rejected_goal_evidence") and not result["delivery"][0]["supported"] and not facts
            assert set(gaps) == {"g2"} and "未核实所问原文" in gaps["g2"] and notice in gaps["g2"] and page in gaps["g2"]
    asyncio.run(exercise())


def test_source_appendix_cites_only_reviewed_answer_sources():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        context_url = "https://example.net/context"
        batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
            goals=[CATALOG_GOAL], assignment=CATALOG_GOAL, limits={"web_fetch": 2})
        title_key = batch.source(URL, CATALOG_TITLE)
        context_key = batch.source(context_url, CATALOG_DATE)
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "只核实目录名称", "claims": [
            {"goal_id": "g1", "evidence_id": title_key, "quote": CATALOG_TITLE},
            {"goal_id": "g1", "evidence_id": context_key, "quote": CATALOG_DATE}]})
        batch.close()
        result = await run.review_tool((batch.task.research_id, 1)).ainvoke({
            "decisions": [catalog_decision(), catalog_decision(1, contribution="source_scope")]})
        assert result["status"] == "recorded"
        assert run.missing_source_links("") == [URL]
        assert run.missing_source_links(f"[原文]({URL})", research_ids=[batch.task.research_id]) == []
    asyncio.run(exercise())


def test_web_continuation_reuses_trusted_temporary_role_and_preserves_official_source_gap():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        goal = "核实测试规程的实施日期，附发布方详情页原文。"
        gap = "已读资料未提供用户指定发布方的实施日期原文。"
        binding = ("owner", "thread", "project", "temporary", "reader", ("web_fetch",), False)
        batch = run.begin(research_id=None, binding=binding, goals=[goal], assignment=goal, limits={"web_fetch": 1})
        called = []

        async def execute(action: dict):
            called.append(action["role"])
            if action.get("research_id"):
                assert run.continuation_binding(action["research_id"], scope=binding[:4] + (action["role"],)) == binding
                return {"state": "failed", "error_code": "source_unavailable"}
            key = batch.source(URL, CATALOG_DATE)
            await batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "仅读到第三方资料", "gaps": [gap],
                "claims": [{"goal_id": "g1", "evidence_id": key, "quote": CATALOG_DATE}]})
            batch.close()
            data = accepted_delivery("第三方目录交接")
            data["delegation_receipt"].update(expert="temporary", role="reader")
            return {"state": "succeeded", "data": {**data, "research": batch.result("")}}

        initial, retry = dispatch(goal, "g1", "read"), dispatch(goal, "g1", "retry")
        initial["args"]["action"]["tools"] = ["web_fetch"]
        retry["args"]["action"].update(research_id=batch.task.research_id, role="another reader", tools=["web_fetch"],
                                         task=goal + "\n按已获授权的另一发布方来源核对。")
        model = ReviewModel(responses=[route(goal, need="public_source"), AIMessage(content="", tool_calls=[initial]),
            tool_call("research_review", {"decisions": [catalog_decision(statement=CATALOG_STATEMENTS[1], contribution="source_scope")],
                                           "goal_gaps": {"g1": gap}}, "check"),
            AIMessage(content="", tool_calls=[retry]), AIMessage(content="已取得用户要求的官方原文。")])
        scope = StructuredTool.from_function(coroutine=execute, name="ndt_action", description="Read the requested record")
        graph = create_agent(model, tools=[scope], middleware=[ResearchMiddleware(run, lead=True),
                             FormalDraftDelegationMiddleware(run, web_search_enabled=True)])
        final = (await graph.ainvoke({"messages": [HumanMessage(content=goal, id="catalog-source-required")]}))["messages"][-1]
        assert called == ["reader", "reader"]
        result, = final.additional_kwargs["ndt_delivery"]["goals"]
        assert result["status"] == "gap" and gap in result["answer"] and not result["source_call_ids"]
        assert URL not in final.text
    asyncio.run(exercise())


@pytest.mark.parametrize("literal", [False, True])
def test_catalog_correction_reuses_saved_decisions_without_upgrading_old_body_submission(literal):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch, key = await catalog_batch(run)
        ref = batch.result("")
        goals = {"g1": CATALOG_GOAL}
        run.goal_review_handoff(ref, "turn", goals, ["g1"])
        result = await run.review_tool((ref["research_id"], 1)).ainvoke({
            "decisions": [catalog_decision(i) for i in range(2)],
            "goal_evidence": [fact("g1", key, 0, "无引文支持的新增适用性结论。")]})
        assert result["rejected_goal_evidence"][0]["reason"] == "unknown_reviewed_excerpt"
        assert run.pending_reviews()[0]["pending_user_goals"] == ["g1"]
        restored = ResearchRun.restore(run.config, run.export_state())
        corrected = await restored.review_tool((ref["research_id"], 1)).ainvoke({"decisions": [],
            "goal_evidence": [catalog_fact(key, CATALOG_TITLE if literal else 0)]})
        assert corrected["status"] == "recorded" and not corrected.get("rejected_goal_evidence")
        assert not restored.pending_reviews()
        assert [f["statement"] for f in restored.goal_review_handoff(ref, "turn", goals, ["g1"])[1]] == CATALOG_STATEMENTS
    asyncio.run(exercise())


@pytest.mark.parametrize("literal", [False, True])
def test_catalog_same_passage_for_two_assigned_fields_maps_by_goal_before_resolving_quote(literal):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        goals = {"g1": "核对该记录的名称", "g2": "核对该记录的实施日期"}
        batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
                          goals=list(goals.values()), assignment="；".join(goals.values()), limits={"web_fetch": 1})
        quote = CATALOG_TITLE + " " + CATALOG_DATE
        key = batch.source(URL, quote)
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "已读目录字段", "claims": [
            {"goal_id": gid, "evidence_id": key, "quote": quote} for gid in goals]})
        batch.close()
        ref = batch.result("")
        run.goal_review_handoff(ref, "turn", goals, list(goals))
        result = await run.review_tool((ref["research_id"], 1)).ainvoke({
            "decisions": [catalog_decision(i) for i in range(2)],
            "goal_evidence": [catalog_fact(key, quote if literal else i, goal=gid) for i, gid in enumerate(goals)]})
        assert result["status"] == "recorded" and not result.get("rejected_goal_evidence")
        facts = run.goal_review_handoff(ref, "turn", goals, list(goals))[1]
        assert [(f["goal_id"], f["statement"]) for f in facts] == list(zip(goals, CATALOG_STATEMENTS))
    asyncio.run(exercise())


def test_goal_evidence_wire_and_runtime_agree_about_catalog_body_boundary():
    from app.ndt.research import GoalEvidence

    schema = Draft202012Validator(GoalEvidence.model_json_schema())
    for source_kind, support_level, allowed in [("catalog_record", "metadata", True), ("document", "body", True),
                                               ("catalog_record", "body", False), ("document", "metadata", False)]:
        value = catalog_fact("example-evidence", 0, source_kind=source_kind, support_level=support_level)
        assert schema.is_valid(value) is allowed
        if allowed:
            assert GoalEvidence.model_validate(value)
        else:
            with pytest.raises(ValidationError):
                GoalEvidence.model_validate(value)


def test_single_catalog_question_delivers_reviewed_fields_without_worker_or_lead_extensions():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        key = hashlib.sha256((URL + hashlib.sha256(CATALOG_BODY.encode()).hexdigest()).encode()).hexdigest()[:24]
        async def execute(action: dict):
            batch, source = await catalog_batch(run)
            assert source == key
            return {"state": "succeeded", "data": {**accepted_delivery("擅自宣称适用于所有工程"), "research": batch.result("")}}
        model = ReviewModel(responses=[route(CATALOG_GOAL, need="public_source"),
            AIMessage(content="", tool_calls=[dispatch(CATALOG_GOAL, "g1", "read")]),
            tool_call("research_review", {"decisions": [catalog_decision(i) for i in range(2)],
                "goal_evidence": [catalog_fact(key, i) for i in range(2)]}, "check"),
            review({"goal_id": "g1", "answer": "适用于所有工程", "source_call_ids": ["read"]})])
        worker = StructuredTool.from_function(coroutine=execute, name="ndt_action", description="Read the catalog")
        graph = create_agent(model, tools=[worker], middleware=[ResearchMiddleware(run, lead=True),
                             FormalDraftDelegationMiddleware(run, web_search_enabled=True)])
        messages = (await graph.ainvoke({"messages": [HumanMessage(content=CATALOG_GOAL, id="catalog-turn")]}))["messages"]
        assert "ndt_delivery" in messages[-1].additional_kwargs, [(m.type, m.text, getattr(m, "tool_calls", [])) for m in messages]
        final, = messages[-1].additional_kwargs["ndt_delivery"]["goals"]
        assert final["status"] == "completed" and final["source_call_ids"] == ["read"]
        assert all(statement in final["answer"] for statement in CATALOG_STATEMENTS)
        assert CATALOG_TITLE in final["answer"] and CATALOG_DATE in final["answer"] and URL in final["answer"]
        assert "所有工程" not in final["answer"] and "现行" not in final["answer"]
    asyncio.run(exercise())


@pytest.mark.parametrize(("selected_count", "second_verdict", "second_contribution"), [
    (1, "supported", "answer"), (2, "supported", "answer"),
    (1, "unsupported", "answer"), (1, "supported", "source_scope"),
])
def test_document_handoff_keeps_distinct_reviewed_facts_without_reviving_overridden_statements(
    selected_count, second_verdict, second_contribution,
):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        goal = "Verify the notice's closing time and required sample count."
        batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
                          goals=[goal], assignment=goal, limits={"web_fetch": 1})
        key = batch.source(URL, DATE + "\n" + COUNT)
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "Read both fields", "claims": [
            {"goal_id": "g1", "evidence_id": key, "quote": quote} for quote in (DATE, COUNT)]})
        batch.close()
        ref = batch.result("")
        goals = {"g1": goal}
        run.goal_review_handoff(ref, "turn", goals, ["g1"])
        decisions = [{"claim_index": index, "verdict": "supported", "statement": quote,
                      "source_kind": "document", "support_level": "body", "reason": "The notice states this field."}
                     for index, quote in enumerate((DATE, COUNT))]
        decisions[1].update(verdict=second_verdict, contribution=second_contribution)
        narrowed = "截止时间是6月30日中午。"
        result = await run.review_tool((ref["research_id"], 1)).ainvoke({"decisions": decisions,
            "goal_evidence": [fact("g1", key, index, statement)
                              for index, statement in enumerate((narrowed, COUNT)[:selected_count])]})
        assert result["status"] == "recorded" and not result.get("rejected_goal_evidence")
        restored = ResearchRun.restore(run.config, run.export_state())
        _, facts = restored.goal_review_handoff(ref, "turn", goals, ["g1"])
        expected = [narrowed] + ([COUNT] if second_verdict == "supported" and second_contribution == "answer" else [])
        assert [item["statement"] for item in facts] == expected
        assert all(item["goal_id"] == "g1" and item["content_hash"] == batch.task.evidence[key]["content_hash"] for item in facts)
    asyncio.run(exercise())


def test_final_document_answer_keeps_both_reviewed_fields_of_one_goal():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        goal = "Verify the notice's closing time and required sample count."
        body = DATE + "\n" + COUNT
        key = hashlib.sha256((URL + hashlib.sha256(body.encode()).hexdigest()).encode()).hexdigest()[:24]

        async def execute(action: dict):
            batch = run.begin(research_id=None, binding=("owner", "thread", "project", "reader"),
                              goals=[goal], assignment=goal, limits={"web_fetch": 1})
            assert batch.source(URL, body) == key
            await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "Both fields read", "claims": [
                {"goal_id": "g1", "evidence_id": key, "quote": quote} for quote in (DATE, COUNT)]})
            batch.close()
            return {"state": "succeeded", "data": {**accepted_delivery("Read the notice"), "research": batch.result("")}}

        decisions = [{"claim_index": index, "verdict": "supported", "statement": quote,
                      "source_kind": "document", "support_level": "body", "reason": "The notice states this field."}
                     for index, quote in enumerate((DATE, COUNT))]
        model = ReviewModel(responses=[route(goal, need="public_source"),
            AIMessage(content="", tool_calls=[dispatch(goal, "g1", "read")]),
            tool_call("research_review", {"decisions": decisions, "goal_evidence": [fact("g1", key, 0, DATE)]}, "check"),
            review({"goal_id": "g1", "answer": "Unreviewed extension", "source_call_ids": ["read"]})])
        worker = StructuredTool.from_function(coroutine=execute, name="ndt_action", description="Read the notice")
        graph = create_agent(model, tools=[worker], middleware=[ResearchMiddleware(run, lead=True),
                             FormalDraftDelegationMiddleware(run, web_search_enabled=True)])
        messages = (await graph.ainvoke({"messages": [HumanMessage(content=goal, id="notice-turn")]}))["messages"]
        final, = messages[-1].additional_kwargs["ndt_delivery"]["goals"]
        assert final["status"] == "completed" and final["source_call_ids"] == ["read"]
        assert DATE in final["answer"] and COUNT in final["answer"] and URL in final["answer"]
        assert "Unreviewed extension" not in final["answer"]
    asyncio.run(exercise())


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


@pytest.mark.parametrize(("submission", "worker_claim"), [
    ("evidence", True), ("evidence", False), ("gap", True), ("gap", False), ("decisions", True),
])
def test_single_public_goal_binds_review_scope_before_accepting_goal_fields(submission, worker_claim):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        goal = GOALS["g2"]
        key = hashlib.sha256((URL + hashlib.sha256(COUNT.encode()).hexdigest()).encode()).hexdigest()[:24]

        async def execute(action: dict):
            batch = start(run)
            assert batch.source(URL, COUNT) == key
            claims = [{"goal_id": "g1", "evidence_id": key, "quote": COUNT}] if worker_claim else []
            await batch.progress_tool().ainvoke({"outcome": "complete" if claims else "blocked", "summary": "已读通知",
                                                 "claims": claims, "gaps": [] if claims else [goal]})
            batch.close()
            return {"state": "succeeded", "data": {**accepted_delivery("通知摘要"), "research": batch.result("")}}

        verdict = {**decision(), "verdict": "uncertain"} if submission == "gap" else decision()
        args = {"decisions": [verdict] if worker_claim else []}
        if submission == "evidence":
            args["goal_evidence"] = [fact("g1", key, COUNT, "每份提交三个样本。")]
        elif submission == "gap":
            args["goal_gaps"] = {"g1": "未能确认该通知属于所问来源。"}
        row = {"goal_id": "g1", "status": "gap"} if submission == "gap" else {
            "goal_id": "g1", "answer": "每份提交三个样本。 " + URL, "source_call_ids": ["read"]}
        model = ReviewModel(responses=[route(goal, need="public_source"),
            AIMessage(content="", tool_calls=[dispatch(goal, "g1", "read")]),
            tool_call("research_review", args, "check"), review(row)])
        worker = StructuredTool.from_function(coroutine=execute, name="ndt_action", description="Read the notice")
        graph = create_agent(model, tools=[worker], middleware=[ResearchMiddleware(run, lead=True),
                             FormalDraftDelegationMiddleware(run, web_search_enabled=True)])
        messages = (await graph.ainvoke({"messages": [HumanMessage(content=goal, id="single-goal-turn")]}))["messages"]
        result = next(json.loads(m.text) for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == "check")
        assert result["status"] == "recorded"
        task, = run.tasks.values()
        assert task.goal_review_scope["assigned"] == ["g1"]
        assert task.goal_review_scope["goals"] == {"g1": goal}
        final, = messages[-1].additional_kwargs["ndt_delivery"]["goals"]
        assert final["status"] == ("gap" if submission == "gap" else "completed")
        if submission != "gap":
            assert URL in final["answer"] and final["source_call_ids"] == ["read"]
    asyncio.run(exercise())


def test_legacy_unscoped_review_only_advertises_its_claim_review_capability():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        batch = start(run)
        key = batch.source(URL, COUNT)
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "已读通知",
                                             "claims": [{"goal_id": "g1", "evidence_id": key, "quote": COUNT}]})
        batch.close()
        request = ModelRequest(model=ReviewModel(responses=[]), tools=[run.review_tool()], messages=[],
                               state={"messages": []}, runtime=SimpleNamespace(context={}))
        bound, _ = run.bind_review_request(request, {(batch.task.research_id, 1)})
        tool, = bound.tools
        schema = convert_to_openai_tool(tool)["function"]["parameters"]
        assert not {"goal_evidence", "goal_gaps", "read_source"}.intersection(schema["properties"])
        assert Draft202012Validator(schema).is_valid({"decisions": [decision()]})
        assert (await tool.ainvoke({"decisions": [decision()]}))["status"] == "recorded"
    asyncio.run(exercise())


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


@pytest.mark.parametrize("found_official_record", [True, False])
def test_continued_review_recovers_from_source_count_without_treating_sources_as_claims(found_official_record):
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        actor = ("owner", "thread", "project", "reader")
        goal = "只核实 SYN 101-2035 的实施日期。"
        goals = {"g1": f"{goal}\n交付要求（citation）：附国家标准官网原文及链接。"}
        missing = "尚未取得对应版次国家标准官网上的实施日期原文。"
        old_url = "https://openstd.samr.gov.cn/bzgk/std/newGbInfo?hcno=old"
        new_url = "https://openstd.samr.gov.cn/bzgk/std/newGbInfo?hcno=current"
        third_party = "https://example.org/record/current"
        old_date, new_date = "实施日期 2025-07-01", "实施日期 2035-07-01"
        first = run.begin(research_id=None, binding=actor, goals=[goal], assignment=goal, limits={"web_fetch": 1})
        old_key = first.source(old_url, f"标准号 SYN 101-2025\n{old_date}")
        await first.progress_tool().ainvoke({"outcome": "blocked", "summary": "仅找到旧版", "gaps": [missing],
            "claims": [{"goal_id": "g1", "evidence_id": old_key, "quote": old_date}]})
        first.close()
        ref = first.result("")
        run.goal_review_handoff(ref, "turn", goals, ["g1"])
        initial = await run.review_tool((ref["research_id"], 1)).ainvoke({
            "decisions": [catalog_decision(statement="旧版实施日期。", contribution="source_scope")], "goal_gaps": {"g1": missing}})
        assert initial["status"] == "recorded" and not initial["delivery"][0]["supported"]

        current = run.begin(research_id=ref["research_id"], binding=actor, goals=[goal], assignment=goal, limits={"web_fetch": 2})
        current.source(third_party, f"标准号 SYN 101-2035\n{new_date}")
        if found_official_record:
            key = current.source(new_url, f"标准号 SYN 101-2035\n{new_date}")
            await current.progress_tool().ainvoke({"outcome": "complete", "summary": "已取得正确版次官网原文",
                "claims": [{"goal_id": "g1", "evidence_id": key, "quote": new_date}]})
        else:
            await current.progress_tool().ainvoke({"outcome": "blocked", "summary": "第三方来源不能补交", "claims": [], "gaps": [missing]})
        current.close()
        ref = current.result("")
        pages, _ = run.goal_review_handoff(ref, "turn", goals, ["g1"])
        assert len(pages) == (3 if found_official_record else 2)
        pending, = run.pending_reviews()
        expected = [0] if found_official_record else []
        assert pending["batch"] == 2 and pending["required_claim_indices"] == expected
        request = ModelRequest(model=ReviewModel(responses=[]), tools=[run.review_tool()], messages=[])
        binding = (ref["research_id"], 2)
        bound, _ = run.bind_review_request(request, {binding}, goals)
        tool, = bound.tools
        schema = Draft202012Validator(convert_to_openai_tool(tool)["function"]["parameters"])
        correct = ({"decisions": [catalog_decision(statement="官网记录实施日期为 2035-07-01。")],
                    "goal_evidence": [catalog_fact(key, 0)]} if found_official_record
                   else {"decisions": [], "goal_gaps": {"g1": missing}})
        guessed = {"decisions": [catalog_decision(0, claim_index=i) for i in range(4)], "goal_gaps": {"g1": missing}}
        assert schema.is_valid(correct) and not schema.is_valid(guessed)
        if found_official_record:
            assert not schema.is_valid({"decisions": [catalog_decision(0, claim_index=1)]})
        rejected = await tool.ainvoke(guessed)
        assert rejected["status"] == "rejected" and rejected["batch"] == 2
        assert rejected["required_claim_indices"] == expected and rejected["submitted_claim_indices"] == [0, 1, 2, 3]
        assert not run.review_stalled() and current.task.review is None

        restored = ResearchRun.restore(run.config, run.export_state())
        accepted = await restored.review_tool(binding).ainvoke(correct)
        assert accepted["status"] == "recorded" and not restored.pending_reviews()
        gaps = {}
        _, facts = restored.goal_review_handoff(ref, "turn", goals, ["g1"], reviewed_gaps=gaps)
        if found_official_record:
            proof, = facts
            assert (proof["url"], proof["quote"], proof["status"]) == (new_url, new_date, "completed")
        else:
            assert not facts and gaps == {"g1": missing}
        assert old_url not in restored.missing_source_links("") and third_party not in restored.missing_source_links("")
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


@pytest.mark.parametrize("repeated_offset", [12000, 12001])
def test_lead_can_page_a_stored_body_without_web_calls_or_source_escalation(repeated_offset):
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
        repeated_page = await tool.ainvoke({"read_source": {**request, "offset": repeated_offset}})
        assert repeated_page["body"] == body[repeated_offset:] and run.review_progress["stalls"] == 1
        first_page = await tool.ainvoke({"read_source": {**request, "offset": 0}})
        assert first_page["next_offset"] == 12000 and run.review_progress["stalls"] == 0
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
