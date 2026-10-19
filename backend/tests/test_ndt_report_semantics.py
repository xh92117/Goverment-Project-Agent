"""Report/source comparison uses saved full text and keeps writes separate."""
import asyncio
import copy
import json
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import update
from test_ndt_report_validation import create, receipt
from test_ndt_result_references import seed_results, snapshot
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.models import NdtPublishedAnalysisResultRow
from app.ndt.report_review import load_report_context, review_report_handoff, validate_review, review_material, TOOL_NAME
from app.ndt.schemas import NdtDeliverableCreateRequest, NdtDeliverablePatchRequest
from app.ndt.research import ResearchMiddleware, ResearchRun
from deerflow.config.subagents_config import ResearchBudgetConfig

BAD = "本项目采用冲击回波法进行检测。"
GOOD = "项目登记方法：冲击回波法。合成清单共12条记录，10条完整；R11缺日期，R12缺备注。不能作工程判定。"
SOURCE = "合成清单共12条记录，10条完整；R11缺日期，R12缺备注。不能作工程判定。"


async def seed(ndt, text=GOOD, *, legacy=False):
    _, pub, _ = await seed_results(ndt)
    async with ndt.sf() as session:
        row = await session.get(NdtPublishedAnalysisResultRow, pub)
        row.snapshot_json = {**row.snapshot_json, "vendor_result": {"summary": SOURCE}, "warnings": ["合成资料，不是实际检测"]}
        await session.commit()
    if legacy:
        draft = await ndt.datasets.projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest(**create([pub], text)["draft"]), idempotency_key="legacy")
        saved = await ndt.execute({"operation": "draft_read", "deliverable_id": draft.deliverable_id})
    else:
        saved = await ndt.execute(create([pub], text))
    delivery = (await ndt.review_report_delivery(await receipt(ndt, [saved])))["report_delivery"]
    return saved, delivery, await load_report_context(ndt, delivery)


def decision(context, *, reject=False):
    reports = []
    for report in review_material(context)["reports"]:
        evidence = next(e["evidence_id"] for e in report["evidence"] if e["text"] == SOURCE)
        checks = []
        for block in report["blocks"]:
            check = {"block_index": block["block_index"], "claim_type": "result", "verdict": "supported",
                     "source_ids": [evidence], "reason": "来源明确给出相同内容。"}
            if block["field"] == "title":
                check.update(claim_type="none", verdict="not_applicable", source_ids=[])
            elif reject and BAD in block["text"]:
                check.update(claim_type="actual_activity", verdict="needs_revision", source_ids=[],
                             reason="来源只证明登记方法和合成资料，不能声称实际检测。")
            checks.append(check)
        reports.append({"report_index": report["report_index"], "checks": checks})
    return {"reports": reports}


def registration_id(context):
    return next(e["evidence_id"] for e in review_material(context)["reports"][0]["evidence"]
                if e["kind"] == "project_registration")


def model_review(args):
    return ModelResponse(result=[AIMessage(content="已经正式批准", tool_calls=[
        {"name": TOOL_NAME, "id": "review", "args": args}],
        usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})])


def request(messages=None):
    return ModelRequest(model=CaptureModel(responses=[]), messages=messages or [HumanMessage(content="生成报告")],
                        system_message=SystemMessage(content="协调者：按专家摘要交付，不进行业务判断。"),
                        tools=[], model_settings={}, state={}, runtime=None)


@pytest.mark.parametrize("reject", [True, False])
def test_actual_report_source_review_never_writes_or_promotes_author_claim(ndt, reject):
    async def run():
        _, delivery, context = await seed(ndt, GOOD + (BAD if reject else ""))
        before = await snapshot(ndt)
        handler = AsyncMock(return_value=model_review(decision(context, reject=reject)))
        result = (await review_report_handoff(request(), handler, ndt, delivery)).result[0]
        passed = result.additional_kwargs[TOOL_NAME]
        assert passed["status"] == "model_reviewed" and not passed["engineering_approval"]
        assert passed["delivery_status"] == ("needs_revision" if reject else "passed")
        assert not result.tool_calls and "已经正式批准" not in result.content
        assert result.usage_metadata["total_tokens"] == 15
        assert await snapshot(ndt) == before and handler.await_count == 1
        sent = handler.call_args.args[0]
        assert sent.tool_choice == TOOL_NAME and sent.model_settings["stream"] is False
        assert "只作只读核对" in sent.system_message.content and "协调者" not in sent.system_message.content
        assert BAD in sent.messages[0].content if reject else "登记方法" in sent.messages[0].content
        assert SOURCE in sent.messages[0].content and len(sent.messages) == 1
    asyncio.run(run())


@pytest.mark.parametrize("fault", ["extra_field", "missing_report", "duplicate_report", "claim_type", "copied_quote", "missing_block", "duplicate_block", "source_id", "no_evidence", "not_applicable", "empty_reason", "negative_id", "none_evidence", "boolean_id", "duplicate_evidence", "unexplained_support"])
def test_malformed_or_unbound_model_review_is_unreviewed(ndt, fault):
    async def run():
        _, delivery, context = await seed(ndt)
        args = decision(context)
        check = args["reports"][0]["checks"][-1]
        if fault == "extra_field": args["approval"] = "granted"
        elif fault == "missing_report": args["reports"] = []
        elif fault == "duplicate_report": args["reports"] *= 2
        elif fault == "claim_type": check["claim_type"] = "approved"
        elif fault == "copied_quote": check["source_quotes"] = ["invented"]
        elif fault == "missing_block": args["reports"][0]["checks"].pop()
        elif fault == "duplicate_block": args["reports"][0]["checks"].append(copy.deepcopy(check))
        elif fault == "source_id": check["source_ids"] = [20000]
        elif fault == "no_evidence": check["source_ids"] = []
        elif fault == "not_applicable": check["verdict"] = "not_applicable"
        elif fault == "negative_id": check["source_ids"] = [-1]
        elif fault == "none_evidence": check.update(claim_type="none", verdict="not_applicable")
        elif fault == "boolean_id": check["source_ids"] = [True]
        elif fault == "duplicate_evidence": check["source_ids"] *= 2
        elif fault == "unexplained_support": check["reason"] = ""
        else: check.update(verdict="needs_revision", reason=" ")
        result = (await review_report_handoff(request(), AsyncMock(return_value=model_review(args)), ndt, delivery)).result[0]
        assert result.additional_kwargs[TOOL_NAME]["status"] == "unreviewed" and not result.tool_calls
        assert "语义复核未完成" in result.content
    asyncio.run(run())


@pytest.mark.parametrize("change", ["body", "source", "read_error"])
def test_change_during_review_invalidates_verdict(ndt, monkeypatch, change):
    async def run():
        saved, delivery, context = await seed(ndt)
        async def handler(req):
            if change == "body":
                await ndt.datasets.projects.update_deliverable(saved["data"]["deliverable_id"],
                    NdtDeliverablePatchRequest(expected_version=1, content=GOOD + "新版本"), idempotency_key="concurrent")
            elif change == "source":
                async with ndt.sf() as session:
                    await session.execute(update(NdtPublishedAnalysisResultRow).values(snapshot_json={"summary": "changed"}))
                    await session.commit()
            else:
                monkeypatch.setattr(ndt.datasets.projects, "get_current_deliverable_version", AsyncMock(side_effect=RuntimeError("offline")))
            return model_review(decision(context))
        result = (await review_report_handoff(request(), handler, ndt, delivery)).result[0]
        assert result.additional_kwargs[TOOL_NAME]["status"] == "unreviewed"
    asyncio.run(run())


@pytest.mark.parametrize("fault", ["missing_tool", "other_tool", "truncated"])
def test_unusable_model_output_cannot_dispatch_a_write(ndt, fault):
    async def run():
        _, delivery, context = await seed(ndt)
        response = model_review(decision(context))
        if fault == "missing_tool": response.result[0].tool_calls = []
        elif fault == "other_tool": response.result[0].tool_calls[0]["name"] = "ndt_action"
        else: response.result[0].invalid_tool_calls = [{"name": TOOL_NAME, "args": "{", "id": "bad", "error": "truncated", "type": "invalid_tool_call"}]
        before = await snapshot(ndt)
        result = (await review_report_handoff(request(), AsyncMock(return_value=response), ndt, delivery)).result[0]
        assert result.additional_kwargs[TOOL_NAME]["status"] == "unreviewed" and not result.tool_calls and not result.invalid_tool_calls
        assert await snapshot(ndt) == before
    asyncio.run(run())


def test_full_text_and_only_linked_sources_are_sent(ndt):
    async def run():
        _, delivery, context = await seed(ndt, GOOD * 160 + BAD)
        await seed_results(ndt, owner="owner-b", project="foreign-project")
        assert context["reports"][0]["body"].endswith(BAD)
        assert len(context["reports"][0]["body"]) > 8000
        assert len(context["reports"][0]["sources"]) == 3
        assert "foreign-project" not in json.dumps(context)
        assert await load_report_context(ndt, delivery) == context
    asyncio.run(run())


@pytest.mark.parametrize("fault", ["oversize", "foreign", "missing"])
def test_unavailable_complete_context_blocks_review(ndt, monkeypatch, fault):
    async def run():
        _, delivery, _ = await seed(ndt)
        if fault == "oversize": monkeypatch.setattr("app.ndt.report_review.MAX_CONTEXT_CHARS", 10)
        elif fault == "foreign": ndt.project_id = "other-project"
        else: monkeypatch.setattr(ndt.datasets.projects, "get_deliverable", AsyncMock(side_effect=RuntimeError("offline")))
        handler = AsyncMock()
        result = (await review_report_handoff(request(), handler, ndt, delivery)).result[0]
        assert result.additional_kwargs[TOOL_NAME]["status"] == "unreviewed" and handler.await_count == 0
    asyncio.run(run())


def test_formal_handoff_uses_review_instead_of_discarded_final_answer(ndt):
    async def run():
        saved, _, context = await seed(ndt, GOOD + BAD)
        packet = await receipt(ndt, [saved])
        handler = AsyncMock(return_value=model_review(decision(context, reject=True)))
        messages = [HumanMessage(content="生成报告"), AIMessage(content="", tool_calls=[{
            "name": "ndt_action", "id": "delegation", "args": {"action": {"operation": "delegate"}}}]),
            ToolMessage(content=json.dumps({"state": "succeeded", "data": packet}), name="ndt_action", tool_call_id="delegation")]
        result = await FormalDraftDelegationMiddleware(operations=ndt).awrap_model_call(request(messages), handler)
        assert result.result[0].additional_kwargs[TOOL_NAME]["delivery_status"] == "needs_revision"
        assert handler.await_count == 1 and "实际检测" in result.result[0].content
    asyncio.run(run())


def test_validation_is_atomic_across_multiple_reports(ndt):
    async def run():
        _, _, context = await seed(ndt)
        context["reports"].append(copy.deepcopy(context["reports"][0]))
        args = decision(context)
        args["reports"][1]["checks"][1]["source_ids"] = [9999]
        with pytest.raises(ValueError): validate_review(args, context)
    asyncio.run(run())


def test_registration_alone_cannot_support_an_actual_activity(ndt):
    async def run():
        _, _, context = await seed(ndt, BAD)
        args = decision(context)
        args["reports"][0]["checks"][-1].update(claim_type="actual_activity", source_ids=[registration_id(context)])
        result = validate_review(args, context)
        assert result["reports"][0]["checks"][-1]["verdict"] == "needs_revision"
        assert result["source_scope_checks"][0]["model_verdict"] == "supported"
    asyncio.run(run())


@pytest.mark.parametrize("available", [True, False])
def test_review_uses_existing_model_budget_once_and_no_fake_unknown_usage(ndt, monkeypatch, available):
    async def run():
        _, delivery, context = await seed(ndt)
        args = decision(context)
        if not available:
            monkeypatch.setattr("app.ndt.report_review.MAX_CONTEXT_CHARS", 1)
        ledger = ResearchRun(ResearchBudgetConfig(max_reserved_tokens=100, model_call_token_reserve=50), persist_budget=AsyncMock())
        middleware = ResearchMiddleware(ledger, lead=True)
        provider = AsyncMock(return_value=model_review(args))
        async def review(req):
            return await review_report_handoff(req, provider, ndt, delivery)
        await middleware.awrap_model_call(request(), review)
        assert ledger.model_calls == 1 and ledger.tokens == (15 if available else 0)
        assert ledger.unknown_usage_calls == 0 and ledger.model_reservations == {}
        assert provider.await_count == int(available)
    asyncio.run(run())


def test_real_graph_consumes_review_without_dispatch_and_persists_result(ndt, tmp_path):
    async def run():
        saved, _, context = await seed(ndt, GOOD + BAD)
        packet = await receipt(ndt, [saved])
        model = CaptureModel(responses=model_review(decision(context, reject=True)).result)
        ledger = ResearchRun(ResearchBudgetConfig())
        messages = [HumanMessage(content="生成报告"), AIMessage(content="", tool_calls=[{
            "name": "ndt_action", "id": "delegation", "args": {"action": {"operation": "delegate"}}}]),
            ToolMessage(content=json.dumps({"state": "succeeded", "data": packet}), name="ndt_action", tool_call_id="delegation")]
        before = await snapshot(ndt)
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "review.db")) as saver:
            graph = create_agent(model, tools=[ndt.tool(allowed_operations={"draft_read"})], middleware=[
                ResearchMiddleware(ledger, lead=True), FormalDraftDelegationMiddleware(ledger, ndt)], checkpointer=saver)
            config = {"configurable": {"thread_id": "source-review"}}
            result = await graph.ainvoke({"messages": messages}, config)
            stored = (await graph.aget_state(config)).values["messages"][-1]
        assert result["messages"][-1].additional_kwargs[TOOL_NAME]["delivery_status"] == "needs_revision"
        assert stored.additional_kwargs[TOOL_NAME] == result["messages"][-1].additional_kwargs[TOOL_NAME]
        assert ledger.model_calls == 1 and ledger.tokens == 15 and len(model.captured) == 1
        assert await snapshot(ndt) == before and not stored.tool_calls
    asyncio.run(run())


@pytest.mark.parametrize("text", ["**登记方法：** 冲击回波法", "12 mm 与 12 cm 不同", "R12缺日期，R13备注未知", "文字含\"引号\"与反斜杠\\及\n换行"])
def test_server_resolves_verbatim_quotes_without_model_retyping(ndt, text):
    async def run():
        _, _, context = await seed(ndt, text)
        args = decision(context)
        resolved = validate_review(args, context)
        checks = resolved["reports"][0]["checks"]
        assert [c["report_quotes"][0] for c in checks][1:] == text.splitlines()
        assert all(c["source_quotes"][0]["quote"] == SOURCE for c in checks[1:])
        assert all(c["source_quotes"][0]["path"] == ["snapshot", "vendor_result", "summary"] for c in checks[1:])
        assert "report_quotes" not in args["reports"][0]["checks"][-1]
    asyncio.run(run())


def test_registered_method_can_be_supported_by_registration_without_execution_evidence(ndt):
    async def run():
        _, _, context = await seed(ndt, "项目登记方法为冲击回波法。")
        args = decision(context)
        check = args["reports"][0]["checks"][-1]
        check.update(claim_type="registration_or_plan", source_ids=[registration_id(context)])
        assert validate_review(args, context)["reports"][0]["checks"][-1]["verdict"] == "supported"
        check["claim_type"] = "actual_activity"
        assert validate_review(args, context)["reports"][0]["checks"][-1]["verdict"] == "needs_revision"
        check.update(verdict="not_applicable", source_ids=[])
        with pytest.raises(ValueError, match="non-claim"):
            validate_review(args, context)
    asyncio.run(run())


def test_model_misclassification_cannot_promote_unqualified_metadata_backed_activity(ndt):
    async def run():
        _, delivery, context = await seed(ndt, GOOD + "\n" + BAD)
        args = decision(context)
        args["reports"][0]["checks"][-1].update(claim_type="registration_or_plan",
            source_ids=[registration_id(context)], reason="合成声明证明全文都是登记说明。")
        before = copy.deepcopy(args)
        result = (await review_report_handoff(request(), AsyncMock(return_value=model_review(args)), ndt, delivery)).result[0]
        reviewed = result.additional_kwargs[TOOL_NAME]
        assert reviewed["status"] == "model_reviewed" and reviewed["delivery_status"] == "needs_revision"
        assert reviewed["source_scope_checks"][0]["report_quotes"] == [BAD]
        assert reviewed["source_scope_checks"][0]["model_verdict"] == "supported"
        assert "不能反推未实施" in result.content and args == before
    asyncio.run(run())


def test_every_table_row_requires_review_and_selecting_good_summary_cannot_skip_bad_cells(ndt):
    async def run():
        text = "汇总：27条记录，25条完整。\n\n| 记录 | 日期 | 备注 |\n| --- | --- | --- |\n| A01-A25 | 已填写 | 已填写 |\n| A26 | 缺失 | 已填写 |\n| A27 | 已填写 | 缺失 |"
        _, delivery, context = await seed(ndt, text)
        material = review_material(context)["reports"][0]
        assert len(material["blocks"]) == 6
        assert all(row in [b["text"] for b in material["blocks"]] for row in text.splitlines()[-3:])
        args = decision(context)
        args["reports"][0]["checks"].pop()
        with pytest.raises(ValueError, match="every report block"):
            validate_review(args, context)
        args = decision(context)
        for check in args["reports"][0]["checks"][-3:]:
            check.update(verdict="needs_revision", reason="汇总未列举完整记录的编号，也未说明缺项记录的其他栏位状态。")
        result = (await review_report_handoff(request(), AsyncMock(return_value=model_review(args)), ndt, delivery)).result[0]
        assert result.additional_kwargs[TOOL_NAME]["delivery_status"] == "needs_revision"
        assert "其他栏位" in result.content
    asyncio.run(run())


@pytest.mark.parametrize("text", ["未开展现场检测。", "未使用检测设备。", "未实施质量控制。"])
def test_negative_activity_is_not_supported_by_project_registration(ndt, text):
    async def run():
        _, _, context = await seed(ndt, text, legacy=True)
        args = decision(context)
        args["reports"][0]["checks"][-1].update(claim_type="actual_activity", source_ids=[registration_id(context)])
        assert validate_review(args, context)["reports"][0]["checks"][-1]["verdict"] == "needs_revision"
    asyncio.run(run())


@pytest.mark.parametrize("fault", ["blocks", "indexed_context", "malformed_source"])
def test_indexed_context_is_bounded_and_failure_never_sends_partial_material(ndt, monkeypatch, fault):
    async def run():
        _, delivery, context = await seed(ndt)
        if fault == "blocks": context["reports"][0]["body"] = "正文\n" * 513
        elif fault == "malformed_source": context["reports"][0]["sources"][0]["text"] = "not JSON"
        else: monkeypatch.setattr("app.ndt.report_review.MAX_CONTEXT_CHARS", 50)
        monkeypatch.setattr("app.ndt.report_review.load_report_context", AsyncMock(return_value=context))
        handler = AsyncMock()
        result = (await review_report_handoff(request(), handler, ndt, delivery)).result[0]
        assert result.additional_kwargs[TOOL_NAME]["status"] == "unreviewed" and handler.await_count == 0
        assert result.usage_metadata["total_tokens"] == 0
    asyncio.run(run())


@pytest.mark.parametrize("scope", ["registration", "traceability", "limitation", "administrative", "result"])
def test_actual_activity_needs_observation_content_not_only_limited_source_fields(ndt, scope):
    async def run():
        _, _, context = await seed(ndt, "已检查设备。")
        payload = json.loads(context["reports"][0]["sources"][1]["text"])
        payload["snapshot"].update(provenance={"note": "仅标识来源"}, vendor_result={"summary": SOURCE, "activity": "已检查设备。"})
        context["reports"][0]["sources"][1]["text"] = json.dumps(payload, ensure_ascii=False)
        evidence = next(e for e in review_material(context)["reports"][0]["evidence"]
                        if e["scope"] == scope and (scope != "result" or e["text"] == "已检查设备。"))
        args = decision(context)
        args["reports"][0]["checks"][-1].update(claim_type="actual_activity", source_ids=[evidence["evidence_id"]])
        reviewed = validate_review(args, context)
        assert reviewed["reports"][0]["checks"][-1]["verdict"] == ("supported" if scope == "result" else "needs_revision")
        assert bool(reviewed["source_scope_checks"]) == (scope != "result")
    asyncio.run(run())


def test_project_name_and_draft_date_are_available_without_promoting_them_to_activity(ndt):
    async def run():
        _, _, context = await seed(ndt)
        evidence = review_material(context)["reports"][0]["evidence"]
        name = next(e for e in evidence if e["kind"] == "project_registration" and e["path"] == ["name"])
        created = next(e for e in evidence if e["kind"] == "draft_metadata" and e["path"] == ["created_at"])
        assert name["text"] == (await ndt.datasets.projects.get_project(ndt.project_id)).name
        assert created["text"] and created["scope"] == "administrative"
        args = decision(context)
        args["reports"][0]["checks"][-1].update(claim_type="project_fact", source_ids=[name["evidence_id"]])
        assert validate_review(args, context)["source_scope_checks"] == []
    asyncio.run(run())


def test_repeated_long_source_paths_are_bounded_before_large_projection(ndt):
    async def run():
        _, _, context = await seed(ndt)
        context["reports"][0]["sources"][1]["text"] = json.dumps({"x" * 20000: list(range(1000))})
        assert len(context["reports"][0]["sources"][1]["text"]) < 60000
        with pytest.raises(ValueError, match="Indexed review context"):
            review_material(context)
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["result", "conclusion", "none"])
def test_known_absence_is_checked_even_when_model_misclassifies_it(ndt, kind):
    async def run():
        _, _, context = await seed(ndt, "未开展实际检测活动。", legacy=True)
        args = decision(context)
        check = args["reports"][0]["checks"][-1]
        check["claim_type"] = kind
        if kind == "none":
            check.update(verdict="not_applicable", source_ids=[])
        reviewed = validate_review(args, context)
        assert reviewed["reports"][0]["checks"][-1]["verdict"] == "needs_revision"
        assert reviewed["source_scope_checks"][0]["code"] == "unsupported_activity_claim"
    asyncio.run(run())


@pytest.mark.parametrize("row,structured,rejected", [
    ("| B1-B8 | 完整 | 完整 |", False, True),
    ("| B9 | 缺日期 | 已填写 |", False, True),
    ("| 总记录数 | 12 |", False, False),
    ("| B9 | 缺日期 | 已填写 |", True, False),
])
def test_detail_rows_need_more_than_narrative_and_aggregate_tables_remain_usable(ndt, row, structured, rejected):
    async def run():
        _, _, context = await seed(ndt, row)
        if structured:
            payload = json.loads(context["reports"][0]["sources"][1]["text"])
            payload["snapshot"]["vendor_result"]["records"] = [{"id": "B9", "date": "缺日期", "note": "已填写"}]
            context["reports"][0]["sources"][1]["text"] = json.dumps(payload, ensure_ascii=False)
        args = decision(context)
        if structured:
            args["reports"][0]["checks"][-1]["source_ids"] = [
                e["evidence_id"] for e in review_material(context)["reports"][0]["evidence"] if "records" in e["path"]]
        reviewed = validate_review(args, context)
        assert reviewed["reports"][0]["checks"][-1]["verdict"] == ("needs_revision" if rejected else "supported")
    asyncio.run(run())


@pytest.mark.parametrize("body,evidence,scope,matched", [
    ("- **其中25条记录的日期均已填写。**", "其中25条记录的日期均已填写。", "business", True),
    ("12 mm", "12 cm", "business", False),
    ("已确认合格", "尚未确认合格", "business", False),
    ("| B1-B25 | 完整 |", "25条完整", "business", False),
    ("已完成检测", "已完成检测", "registration", False),
    ("-12", "12", "business", False),
])
def test_exact_business_copy_resolves_false_rejection_without_fuzzy_matching(ndt, body, evidence, scope, matched):
    async def run():
        _, _, context = await seed(ndt, body)
        args = decision(context)
        if scope == "business":
            payload = json.loads(context["reports"][0]["sources"][1]["text"])
            payload["snapshot"]["vendor_result"]["direct_fact"] = evidence
            context["reports"][0]["sources"][1]["text"] = json.dumps(payload, ensure_ascii=False)
        else:
            context["reports"][0]["sources"][0]["text"] = json.dumps({"registered": evidence}, ensure_ascii=False)
        args["reports"][0]["checks"][-1].update(verdict="needs_revision", source_ids=[], reason="错误要求逐条编号。")
        reviewed = validate_review(args, context)
        check = reviewed["reports"][0]["checks"][-1]
        assert check["verdict"] == ("supported" if matched else "needs_revision")
        if matched:
            assert check["source_quotes"][0]["quote"] == evidence
            assert reviewed["source_scope_checks"][0]["model_verdict"] == "needs_revision"
    asyncio.run(run())


@pytest.mark.parametrize("text,is_information", [
    ("本次为合成演示项目，未提供工程计算结果，不能据此作工程判定。", True),
    ("未提供测量波形。", True),
    ("- **尚未提供设备校准资料，无法据此形成合规性结论。**", True),
    ("没有提供测量波形、工程指标、验算结果或合规性结论。", True),
    ("未提供检测记录；不足以据此作出工程判定。", True),
    ("未提供检测记录，但已完成检测。", False),
    ("已检查设备。未提供检测记录。", False),
    ("未提供检测记录，未开展实际检测活动。", False),
    ("未提供检测记录，已经能够作出工程判定。", False),
    ("未使用检测设备。", False),
    ("未提供检测记录，不能据此作不合格判定，但本项目已合格。", False),
    ("未提供已完成检测的证明。", False),
])
def test_information_scope_does_not_require_activity_observations_or_hide_mixed_claims(ndt, text, is_information):
    async def run():
        _, _, context = await seed(ndt, text, legacy=True)
        args = decision(context)
        limitation = next(e["evidence_id"] for e in review_material(context)["reports"][0]["evidence"] if e["scope"] == "limitation")
        args["reports"][0]["checks"][-1].update(claim_type="actual_activity", source_ids=[limitation])
        original = copy.deepcopy(args)
        reviewed = validate_review(args, context)
        check = reviewed["reports"][0]["checks"][-1]
        assert check["verdict"] == ("supported" if is_information else "needs_revision")
        assert check["source_ids"] == [limitation] and args == original
        if is_information:
            assert check["claim_type"] == "conclusion" and check["category"] == "conclusion"
            assert reviewed["source_scope_checks"][0]["code"] == "information_scope_not_activity"
    asyncio.run(run())


@pytest.mark.parametrize("verdict", ["needs_revision", "uncertain", "supported"])
def test_information_scope_correction_never_supplies_evidence_or_upgrades_model_rejection(ndt, verdict):
    async def run():
        _, _, context = await seed(ndt, "未提供工程计算结果，不能据此作工程判定。")
        args = decision(context)
        args["reports"][0]["checks"][-1].update(claim_type="actual_activity", verdict=verdict,
            source_ids=[], reason="来源不足，仍需核对资料是否完整。")
        if verdict == "supported":
            with pytest.raises(ValueError, match="need evidence"):
                validate_review(args, context)
        else:
            check = validate_review(args, context)["reports"][0]["checks"][-1]
            assert check["verdict"] == verdict and check["source_quotes"] == []
            assert check["category"] == "conclusion"
    asyncio.run(run())
