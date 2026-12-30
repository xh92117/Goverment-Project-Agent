"""Exact revision reads and review binding through the project tools."""

import asyncio
import hashlib
import json

import pytest
from langchain_core.messages import AIMessage
from test_ndt_agent_review import tool_call
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.delivery_goals import UserGoal, bind_dispatch
from app.ndt.expert_handoff import ExpertHandoff, build_expert_handoff
from app.ndt.planning import _delegation_action
from app.ndt.review_sections import section_range
from app.ndt.schemas import NdtDeliverableCreateRequest, NdtProjectCreateRequest
from app.ndt.tools import PlanNode


async def write_plan(ndt, title, content):
    saved = await ndt.execute({"operation": "draft_create", "idempotency_key": title,
        "draft": {"kind": "plan", "title": title, "content": content}})
    assert saved["state"] == "succeeded", saved
    return saved["data"]


async def update_plan(ndt, old, content):
    saved = await ndt.execute({"operation": "draft_update", "deliverable_id": old["deliverable_id"], "idempotency_key": "newer",
        "draft": {"expected_version": old["version"], "content": content}})
    assert saved["state"] == "succeeded", saved
    return saved["data"]


def draft_read(version, **kwargs):
    return {"operation": "draft_read", **draft_args(version, **kwargs)}


def draft_args(version, **kwargs):
    return {"deliverable_id": version["deliverable_id"], "version_id": version["version_id"], **kwargs}


def test_bound_version_coverage_ignores_an_unrelated_revision():
    first = {"deliverable_id": "plan", "version_id": "plan-first", "version": 1, "content_hash": "a" * 64, "title": "目标方案"}
    second = {**first, "version_id": "plan-second", "version": 2, "content_hash": "b" * 64}
    other = {**first, "deliverable_id": "other-plan", "version_id": "other-first", "title": "其他方案"}
    actions = [{"operation": "draft_read", "action_id": target["version_id"], "state": "succeeded",
        "output_refs": {**target, "deliverable_kind": "plan", "deliverable_title": target["title"],
                        "draft_read_range": {"start": 0, "end": 5, "total": 5}}} for target in (other, second)]
    packet = {
        "delegation_receipt": {"expert": "ndt-quality-reviewer", "delegation_id": "check", "task_fingerprint": "fingerprint",
                               "execution_status": "completed", "verification": {"status": "tool_verified"}, "actions": actions},
        "quality_submission": {"summary": "复核", "findings": [
            {"target_id": target["version_id"], "verdict": "accepted", "reason": "已核对"} for target in (second, other)]},
    }
    handoff = build_expert_handoff(packet, {}, review_documents=(first, second))
    assert handoff.quality_review.status == "insufficient_evidence"
    assert handoff.quality_review.remaining_target_ids == ["plan-first"]
    assert handoff.quality_review.unverified_target_ids == ["other-first"]
    assert handoff.quality_review.target_labels["plan-first"] == "《目标方案》第1版"
    assert {target.target_id for target in handoff.targets} == {"plan-second"}


def test_explicit_draft_read_survives_new_head_and_preserves_audit(ndt):
    async def run():
        text = "历史方案正文和其余字段"
        first = await write_plan(ndt, "目标方案", text)
        page1 = (await ndt.execute(draft_read(first, max_chars=5)))["data"]
        second = await update_plan(ndt, first, "完全不同的当前版本")
        page2 = (await ndt.execute(draft_read(first, offset=page1["next_offset"])))["data"]
        assert page1["content"] + page2["content"] == text
        assert page1["total_chars"] == page2["total_chars"] == len(text)
        assert page2["next_offset"] is None
        for page in (page1, page2):
            assert page["version_id"] == first["version_id"]
            assert page["version"] == 1
            assert page["content_hash"] == hashlib.sha256(text.encode()).hexdigest()
        refs = [row["references"] for row in await ndt.trace() if row["operation"] == "draft_read"]
        assert all(ref["draft_read_pinned"] is True and ref["version_id"] == first["version_id"] for ref in refs)
        assert sorted(ref["draft_read_range"]["start"] for ref in refs) == [0, 5]
        assert (await ndt.execute(draft_read(first, expected_version=second["version"])))["state"] == "failed"

        other = await write_plan(ndt, "另一份方案", "不同成果")
        assert (await ndt.execute({**draft_read(first), "deliverable_id": other["deliverable_id"]}))["state"] == "failed"

    asyncio.run(run())


def test_version_binding_does_not_cross_project_scope(ndt, monkeypatch):
    async def run():
        projects = ndt.datasets.projects
        other = await projects.create_project(NdtProjectCreateRequest(
            project_id="other-project", name="另一项目", metadata={"schema_version": "1.0.0", "method": "impact_echo"}),
            idempotency_key="other-project")
        draft = await projects.create_deliverable(other.project_id, NdtDeliverableCreateRequest(
            kind="plan", title="外项目方案", content="外项目内容"), idempotency_key="other-plan")
        version = await projects.get_current_deliverable_version(draft.deliverable_id)
        selector = {"deliverable_id": draft.deliverable_id, "version_id": version.version_id}

        async def must_not_start(*args, **kwargs):
            pytest.fail("The reviewer was called for a document in another project.")

        monkeypatch.setattr(ndt, "delegate", must_not_start)
        read = await ndt.execute({"operation": "draft_read", **selector})
        assert read["error_code"] == "permission_denied" and read["data"] is None
        review = await ndt.execute({"operation": "delegate", "expert": "ndt-quality-reviewer", "task": "复核指定方案。",
                                    "review_documents": [selector]})
        assert review["error_code"] == "permission_denied" and review["data"] is None

    asyncio.run(run())


@pytest.mark.parametrize("substitute", [False, True])
def test_review_can_compare_archived_and_current_revisions_of_the_same_plan(ndt, monkeypatch, substitute):
    async def run():
        first = await write_plan(ndt, "目标方案", "首版待补试件")
        second = await update_plan(ndt, first, "新版已填试件")
        other = await write_plan(ndt, "无关成果", "另一份首版")
        reviewed = [other if substitute else first, second]
        reads = [tool_call("read_draft", draft_args(version), f"read-{index}") for index, version in enumerate(reviewed)]
        findings = [{"target_id": version["version_id"], "verdict": "changes_required" if index == 0 and not substitute else "accepted",
            "reason": "方案缺少试件" if index == 0 and not substitute else "已核对",
            **({"required_change": "填写试件编号"} if index == 0 and not substitute else {})}
            for index, version in enumerate(reviewed)]
        model = CaptureModel(responses=[*reads, AIMessage(content=json.dumps({"summary": "复核记录", "findings": findings}))])
        ndt.delegate, _ = real_delegate(ndt, monkeypatch, model)
        node = PlanNode.model_validate({"node_id": "check", "worker": "ndt-quality-reviewer", "task": "复核同一方案的两个版本。",
            "review_documents": [{"deliverable_id": first["deliverable_id"], "version": 1},
                                 {"deliverable_id": second["deliverable_id"], "version_id": second["version_id"]}]})
        result = await ndt.execute(_delegation_action(node, node.task))
        assert result["state"] == "succeeded", result
        handoff = ExpertHandoff.model_validate(result["data"]["expert_handoff"])
        review = handoff.quality_review
        assert review.status == ("insufficient_evidence" if substitute else "changes_required")
        assert review.target_labels == {first["version_id"]: "《目标方案》第1版", second["version_id"]: "《目标方案》第2版"}
        assert set(review.remaining_target_ids) == ({first["version_id"]} if substitute else set())
        assert second["version_id"] in {finding.target_id for finding in review.findings}
        assert other["version_id"] not in {target.target_id for target in handoff.targets}
        action_refs = [action["output_refs"] for action in result["data"]["delegation_receipt"]["actions"]
                       if action["operation"] == "draft_read"]
        assert {ref["version_id"] for ref in action_refs} == {version["version_id"] for version in reviewed}

    asyncio.run(run())


@pytest.mark.parametrize("task,heading", [
    ("复核方案 v1。仅复核「受检对象」章节。", "受检对象"),
    ("复核方案 v1。仅核验第 4 节的试件编号列。", "第4节"),
    ("请整稿复核方案 v1。", None),
    ("复核整份方案，不能只查看某段。仅复核「受检对象」章节是示例。", None),
    ("不要只复核「受检对象」章节。", None),
    ("仅复核「受检对象」章节示例。", None),
])
def test_section_scope_only_comes_from_the_user_assignment(task, heading):
    action = {"operation": "delegate", "expert": "ndt-quality-reviewer", "task": task,
              "review_documents": [{"deliverable_id": "plan", "version": 1, "section_heading": "模型提议的章节"}]}
    bound = bind_dispatch([UserGoal("g1", task, "project", output="review", operation="review")], action)
    assert bound["review_documents"][0].get("section_heading") == heading


def test_section_offsets_are_exact_and_ignore_hidden_headings():
    body = "# 总纲\r\n<!--\r\n## 受检对象\r\n-->\r\n\x60\x60\x60md\r\n## 受检对象\r\n\x60\x60\x60\r\n" + (
        "## 受检对象 ##\r\nP-1\r\n### 备注\r\nP-2\r\n## 结论\r\n其他正文\r\n"
    )
    start, end = body.index("## 受检对象 ##"), body.index("## 结论")
    assert section_range(body, "受检对象") == {"heading": "受检对象", "total": len(body), "start": start, "end": end}
    assert section_range(body, "报告抬头")["issue"] == "missing"
    assert section_range(body + "\r\n## 受检对象\r\n", "受检对象")["issue"] == "ambiguous"


def test_numbered_section_binds_only_exact_ordinal_and_includes_children():
    body = "# 方案\n\n## 14. 补充\n\n## 4. 受检对象\n\n### 4.1 编号\n\n## 5. 结论\n"
    resolved = section_range(body, "第4节")
    assert body[resolved["start"]:resolved["end"]] == "## 4. 受检对象\n\n### 4.1 编号\n\n"
    assert section_range(body + "## 第4节 受检对象\n", "第4节")["issue"] == "ambiguous"


@pytest.mark.parametrize("scoped,read_complete,verdict,expected", [
    (True, True, "accepted", "accepted"),
    (True, True, "changes_required", "changes_required"),
    (True, False, "accepted", "insufficient_evidence"),
    (True, False, "changes_required", "insufficient_evidence"),
    (False, True, "accepted", "insufficient_evidence"),
])
def test_historical_review_uses_bound_scope_for_acceptance(ndt, monkeypatch, scoped, read_complete, verdict, expected):
    async def run():
        body = "# 方案\n\n无关前文。\n\n## 受检对象\n\n| 试件编号 |\n| --- |\n| P-1 |\n\n### 备注\n\n已确认。\n\n## 结论\n\n其他内容。"
        first = await write_plan(ndt, "指定方案", body)
        await update_plan(ndt, first, "# 当前稿\n当前内容")
        start, end = body.index("## 受检对象"), body.index("## 结论")
        page_end = end if read_complete else end - 5
        midpoint = (start + page_end) // 2
        reads = [tool_call("read_draft", draft_args(first, offset=left, max_chars=right - left), f"read-{left}")
                 for left, right in ((start, midpoint), (midpoint, page_end))]
        finding = {"target_id": first["version_id"], "verdict": verdict, "reason": "已逐项核对指定范围。",
                   **({"required_change": "核对 P-1 登记。"} if verdict == "changes_required" else {})}
        model = CaptureModel(responses=[*reads, AIMessage(content=json.dumps({"summary": "阶段结果", "findings": [finding]}))])
        ndt.delegate, _ = real_delegate(ndt, monkeypatch, model)
        task = "复核指定方案 v1。" + ("仅复核「受检对象」章节。" if scoped else "")
        goal = UserGoal("g1", task, "project", output="review", operation="review")
        plan = bind_dispatch([goal], {"operation": "plan", "nodes": [{
            "node_id": "check", "worker": "ndt-quality-reviewer", "task": task,
            "review_documents": [{"deliverable_id": first["deliverable_id"], "version": 1}],
        }]})
        node = PlanNode.model_validate(plan["nodes"][0])
        result = await ndt.execute(_delegation_action(node, node.task))
        assert result["state"] == "succeeded", result
        handoff = ExpertHandoff.model_validate(result["data"]["expert_handoff"])
        review = handoff.quality_review
        assert review.status == expected
        assert bool(review.document_sections) is scoped
        if scoped:
            section = review.document_sections[first["version_id"]]
            assert (section.start, section.end, section.total) == (start, end, len(body))
            assert "「受检对象」章节" in result["data"]["answer"]
        if expected == "insufficient_evidence":
            assert "尚待复核" in review.findings[0].reason

    asyncio.run(run())
