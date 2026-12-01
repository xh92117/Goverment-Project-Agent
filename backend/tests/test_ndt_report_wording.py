"""Known implementation wording must not reach report delivery as clean business prose."""
import asyncio
import json

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_ndt_phase_approvals import setup
from test_ndt_report_recovery import model_call
from test_ndt_report_validation import create, receipt
from test_ndt_result_references import seed_results, snapshot
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import NdtScopeMiddleware
from app.ndt.approvals import ApprovalMiddleware, checkpoint_resume_input
from app.ndt.reports import report_body_issues, report_delivery_summary, report_recovery, report_wording_feedback
from app.ndt.schemas import NdtDeliverableCreateRequest


ISSUE = "implementation_details_in_body"
FACTS = "合成演示资料，尚未复核或定稿。12条记录，10条完整，R11缺日期，R12缺备注。"


@pytest.mark.parametrize("wording", [
    "检测方法：冲击回波法（impact_echo）", "method: IMPACT_ECHO", "方法类别 elastic_wave",
    "本次没有运行SDK、计算或工程判断。", "SDK 输出仅供参考", "sdk execution was skipped",
    "请使用标准检索工具核验后补充。", "通过网页搜索工具查找", "网页读取工具返回内容",
    "主智能体已安排子智能体整理。", "工具调用已完成。", "由工具返回的数据生成。",
    "调用 web_search / web_fetch", "使用 draft_create、draft_update 保存", "research_review 已完成",
    "本次没有运行工程计算软件。", "未调用分析软件。", "软件开发工具包未执行。",
    "该结果已通过评测端确认发布。", "系统内部标识、哈希值、接口字段等未写入正文。",
    "所有数值、单位、缺项均按源资料保留，未做推断或补全。",
])
def test_known_implementation_wording_requires_revision(wording):
    assert ISSUE in report_body_issues(FACTS + "\n" + wording)


@pytest.mark.parametrize("business_text", [
    FACTS, "检测方法：冲击回波法。检测软件：经确认的设备分析软件 3.2。",
    "未提供测量波形、工程指标或验算结果，不能据此作工程判定。",
    "适用标准及条款尚未确认，待具备相应条件的人员核验后补充。",
    "UT、PAUT、TOFD 为已确认的检测方法缩写；采样频率 50 kHz，厚度 12.5 mm。",
    "设备型号 SDK-300，资产编号 SDK300，测点 R11。", "检测工具完好，工作平台稳定。",
    "公开资料仅作参考，不能替代已核验的标准条款。",
    "所有数值均为演示用途，不具有工程含义。", "数据文件的哈希值用于完整性核验。",
])
def test_business_facts_units_equipment_and_uncertainty_are_preserved(business_text):
    assert report_body_issues(business_text) == []
    assert report_wording_feedback(business_text)["matches"] == []


@pytest.mark.parametrize("wording", ["没有运行检测软件", "未调用分析软件", "SDK", "标准检索工具"])
def test_wording_feedback_locates_only_known_phrase_without_copying_source(wording):
    private = "客户私密名称-身份资料-abcdefgh"
    content = FACTS + "\n" + private + "：" + wording + "。" + private
    feedback = report_wording_feedback(content)
    match, = feedback["matches"]
    assert match["field"] == "content" and match["line"] == 2
    assert content[match["start"]:match["end"]] == wording and match["text"] == wording
    assert private not in json.dumps(feedback, ensure_ascii=False)
    assert FACTS not in json.dumps(feedback, ensure_ascii=False)
    assert "不重新起草" in feedback["instruction"] and not feedback["truncated"]


def test_wording_feedback_is_bounded_and_marks_remaining_matches():
    title = "SDK " * 12
    feedback = report_wording_feedback("没有运行检测软件", title=title)
    assert len(feedback["matches"]) == 12 and feedback["truncated"]
    assert all(match["field"] == "title" for match in feedback["matches"])
    assert report_wording_feedback("", title=title)["truncated"] is False
    assert ISSUE in report_body_issues("没有运行检测软件")


def test_multiline_wording_feedback_keeps_exact_offsets_but_bounds_echo():
    content = "前言\n未" + " \n" * 2000 + "执行\t分析软件"
    feedback = report_wording_feedback(content)
    match, = feedback["matches"]
    assert match["line"] == 2 and match["start"] == 3 and match["end"] == len(content)
    assert match["text"] == "未 执行 分析软件"
    assert len(json.dumps(feedback, ensure_ascii=False)) < 1000


@pytest.mark.parametrize("wording", ["没有运行SDK", "未运行 SDK", "并未执行sdk", "没有运行工程计算软件"])
def test_runtime_feedback_targets_the_process_clause_not_a_software_synonym(wording):
    content = FACTS + "本次" + wording + "、计算或工程判断。"
    match, = report_wording_feedback(content)["matches"]
    assert match["text"] == wording
    assert "去除软件运行过程分句" in match["action"] and "不要换成其他软件名称" in match["action"]
    assert "业务限制" in match["action"]


@pytest.mark.parametrize("code", ["impact_echo", "SDK", "标准检索工具"])
def test_actual_full_text_review_catches_legacy_wording_beyond_visible_page(ndt, code):
    async def run():
        _, published, _ = await seed_results(ndt)
        text = FACTS * 300 + "\n" + code
        saved = await ndt.datasets.projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest.model_validate(create([published], text)["draft"]), idempotency_key="legacy")
        before = await snapshot(ndt)
        result = await ndt.execute({"operation": "draft_read", "deliverable_id": saved.deliverable_id, "max_chars": 1000})
        assert code not in result["data"]["content"]
        assert ISSUE in result["data"]["report_review"]["issues"]
        assert result["data"]["report_review"]["checked_chars"] == len(text)
        match, = result["data"]["report_review"]["wording_feedback"]["matches"]
        assert text[match["start"]:match["end"]] == code and match["start"] > 1000
        handoff = await ndt.review_report_delivery(await receipt(ndt, [result]))
        observation = handoff["report_source_observations"]
        assert not observation["write_attempted"] and "report_delivery" not in handoff
        assert observation["status"] == "needs_revision" and "实现术语" in report_delivery_summary(observation["reviews"])
        assert ISSUE in observation["reviews"][0]["issues"]
        assert (await ndt.datasets.projects.get_current_deliverable_version(saved.deliverable_id)).content == text
        assert await snapshot(ndt) == before  # Inspection never edits an existing document.
    asyncio.run(run())


@pytest.mark.parametrize("field", ["content", "title"])
def test_create_preflight_and_write_transaction_share_wording_check(ndt, field):
    async def run():
        _, published, _ = await seed_results(ndt)
        action = create([published], FACTS)
        action["draft"][field] = "冲击回波法（impact_echo）"
        before = await snapshot(ndt)
        assert ISSUE in (await ndt.preflight_report(action)).issues
        blocked = await ndt.execute(action)
        assert blocked["effect_status"] == "not_started" and ISSUE in blocked["data"]["issues"]
        feedback = blocked["data"]["wording_feedback"]
        assert feedback["matches"][0]["field"] == field
        assert feedback["matches"][0]["text"] == "impact_echo"
        assert (await ndt.preflight_report(action)).wording_feedback == feedback
        delivery = await ndt.review_report_delivery(await receipt(ndt, [blocked]))
        assert delivery["report_delivery"]["reviews"][0]["wording_feedback"] == feedback
        assert await snapshot(ndt) == before
    asyncio.run(run())


def test_inherited_legacy_body_requires_real_revision_before_update(ndt):
    async def run():
        _, published, _ = await seed_results(ndt)
        legacy_text = FACTS + "本次未运行 SDK。"
        saved = await ndt.datasets.projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest.model_validate(create([published], legacy_text)["draft"]), idempotency_key="legacy")
        action = {"operation": "draft_update", "deliverable_id": saved.deliverable_id,
                  "draft": {"expected_version": 1, "title": "修订报告"}, "idempotency_key": "update"}
        before = await snapshot(ndt)
        assert ISSUE in (await ndt.preflight_report(action)).issues
        assert (await ndt.execute(action))["effect_status"] == "not_started"
        assert await snapshot(ndt) == before
        action["draft"]["content"] = FACTS + "未提供工程计算结果，不能作工程判定。"
        corrected = await ndt.execute(action)
        assert corrected["data"]["version"] == 2 and corrected["data"]["report_review"]["status"] == "passed"
        actual = await ndt.datasets.projects.get_current_deliverable_version(saved.deliverable_id)
        assert actual.content == action["draft"]["content"] and FACTS in actual.content
    asyncio.run(run())


@pytest.mark.parametrize("repair", ["clean", "repeat"])
def test_wording_repair_preserves_facts_approval_and_attempt_limit(ndt, tmp_path, repair):
    async def run():
        _, published, _ = await seed_results(ndt)
        engine, store, control = await setup(tmp_path)
        tool = ndt.tool(allowed_operations={"draft_create"})
        child = await control.child(key="writer", assignment="保存报告", tools=[tool.name], operations=ndt)
        corrected_text = FACTS + ("检测方法：冲击回波法。" if repair == "clean" else "检测方法：impact_echo。")
        model = CaptureModel(responses=[model_call(create([published], FACTS + "本次没有运行SDK。")),
            model_call(create([published], corrected_text, key="corrected"), "corrected"), AIMessage(content="候选稿")])
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
                graph = create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child),
                    NdtScopeMiddleware(ndt, recover_context=False)], checkpointer=saver)
                config = {"configurable": child.checkpoint_config()}
                result = await graph.ainvoke({"messages": [HumanMessage(content="保存报告")]}, config)
                assert len(model.captured) == 2 and (await snapshot(ndt))[0][1] == 0
                rejection = next(m for m in model.captured[1] if isinstance(m, ToolMessage))
                feedback = json.loads(rejection.content)["data"]["wording_feedback"]
                assert feedback["matches"][0]["text"] == "没有运行SDK"
                assert "不能将登记方法改成已实施" in feedback["instruction"]
                if repair == "repeat":
                    assert not result.get("__interrupt__") and await store.list() == []
                    assert result["messages"][-1].additional_kwargs["report_recovery"]["route"] == "repair_limit"
                    return
                assert result["__interrupt__"] and len(await store.list()) == 1
                approval = control.pending()[0]
                assert approval["proposal"]["reason_code"] == "major_operation"
                await store.decide(approval["approval_id"], revision=approval["revision"], option_id="once", idempotency_key="allow")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            assert not result.get("__interrupt__") and len(await store.list()) == 1
            output = json.loads([m.content for m in result["messages"] if isinstance(m, ToolMessage)][-1])
            saved = await ndt.datasets.projects.get_current_deliverable_version(output["data"]["deliverable_id"])
            assert saved.version == 1 and saved.content == corrected_text
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_wording_issue_routes_to_bounded_repair_and_explains_scope():
    reviews = [{"status": "needs_revision", "issues": [ISSUE]}]
    assert report_recovery(reviews)["route"] == "revise_body"
    assert report_recovery(reviews, repair_attempts=2)["route"] == "repair_limit"
    assert "实现术语" in report_delivery_summary(reviews)
