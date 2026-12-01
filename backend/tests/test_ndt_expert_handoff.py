"""Producer → dependent quality reviewer → lead, with real worker graphs, actions and SQL."""

import asyncio
import json
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from test_ndt_agent_review import tool_call
from test_ndt_auto_delegation import declaration
from test_ndt_collaboration_fixes import deliver, exchange
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.approvals import QualityStageProgress
from app.ndt.delivery_goals import clause_goals, ground_clauses
from app.ndt.expert_handoff import Document, ExpertHandoff, Finding, QualityReview, verify_review_coverage
from app.ndt.roles import EXPERT_SKILLS


class DocumentReviewModel(CaptureModel):
    scenario: str
    other_document: str
    upstream_packets: list

    def _generate(self, messages, *args, **kwargs):
        assigned = next((m.text for m in messages if isinstance(m, HumanMessage) and "上游节点交付" in m.text), None)
        last_tool = next((m for m in reversed(messages) if isinstance(m, ToolMessage)), None)
        if assigned is None:
            response = AIMessage(content="已形成草案。标注信息只留在未复核的专家说明。") if last_tool else tool_call(
                "ndt_action", {"action": {"operation": "draft_create", "idempotency_key": "handoff-plan",
                    "draft": {"kind": "plan", "title": "点位计划",
                        "content": "点位负责人为现场记录员。" if self.scenario == "accept" else "点位负责人待补充。"}}}, "write")
        else:
            packet = json.loads(assigned.split("上游节点交付", 1)[1].split("\n", 1)[1].splitlines()[0])[0]
            self.upstream_packets.append(packet)
            document, = packet["expert_handoff"]["targets"]
            if not last_tool:
                doc_id = self.other_document if self.scenario == "other" else document["deliverable_id"]
                response = tool_call("ndt_action", {"action": {"operation": "draft_read", "deliverable_id": doc_id,
                    "expected_version": document["version"]}}, "read")
            elif self.scenario == "prose":
                response = AIMessage(content="已经全部通过。")
            else:
                verdict = "changes_required" if self.scenario == "change" else "accepted"
                response = AIMessage(content=json.dumps({"summary": "复核交接。", "findings": [{
                    "target_id": document["target_id"], "verdict": verdict,
                    "reason": "负责人栏已填写为现场记录员。" if "点位负责人为现场记录员" in last_tool.text else "负责人栏标为待补充。",
                    "required_change": "填写负责人的姓名或岗位。" if verdict == "changes_required" else ""}]}, ensure_ascii=False))
        return ChatResult(generations=[ChatGeneration(message=response)])


@pytest.mark.parametrize("scenario,expected", [("accept", "accepted"), ("change", "changes_required"),
                                              ("other", "insufficient_evidence"), ("prose", "insufficient_evidence")])
def test_plan_passes_real_revision_and_lead_keeps_review_outcome(ndt, monkeypatch, scenario, expected, record_property):
    async def run():
        other = await ndt.execute({"operation": "draft_create", "idempotency_key": "other",
            "draft": {"kind": "plan", "title": "其他点位计划", "content": "点位负责人待补充。"}})
        model = DocumentReviewModel(responses=[], scenario=scenario, other_document=other["data"]["deliverable_id"], upstream_packets=[])
        ndt.delegate, _ = real_delegate(ndt, monkeypatch, model)
        q = "请形成点位计划，并独立复核负责人栏。"
        action = {"operation": "plan", "nodes": [
            {"node_id": "write", "worker": "ndt-plan-engineer", "task": q, "user_goal_ids": ["g1"],
             "acceptance": "ndt_action_verified", "required_operations": ["draft_create"]},
            {"node_id": "check", "worker": "ndt-quality-reviewer", "task": q, "user_goal_ids": ["g1"], "depends_on": ["write"],
             "acceptance": "ndt_action_verified", "required_operations": ["draft_read"]}]}
        result = await ndt.execute(action)
        writer, checker = result["data"]["nodes"]
        assert writer["state"] == "completed", writer
        handoff = ExpertHandoff.model_validate(writer["data"]["expert_handoff"])
        review_packet = model.upstream_packets[-1]
        assert "标注信息" not in json.dumps(review_packet, ensure_ascii=False)
        assert (handoff.node_id, handoff.user_goal_ids) == ("write", ["g1"])
        version, = handoff.targets
        projected = ExpertHandoff.model_validate(review_packet["expert_handoff"])
        assert projected.summary_access == "withheld" and not projected.summary
        assert review_packet["expert_handoff"]["targets"][0]["action_id"] == handoff.actions[0].action_id
        assert review_packet["expert_handoff"]["targets"][0]["target_id"] == version.target_id
        reviewed = ExpertHandoff.model_validate(checker["data"]["expert_handoff"])
        assert reviewed.quality_review.upstream_delegation_ids == [handoff.delegation_id]
        assert reviewed.quality_review.status == expected
        assert (checker["state"] == "completed") == (expected == "accepted")
        assert (version.target_id in reviewed.quality_review.remaining_target_ids) == (expected == "insufficient_evidence")
        msgs = exchange(q, result["data"], action)
        msgs[-1] = ToolMessage(name="ndt_action", tool_call_id="worker", content=json.dumps(result, ensure_ascii=False))
        reply = await deliver(FormalDraftDelegationMiddleware(operations=ndt), msgs, declaration("professional", "可以直接签发。", "worker"))
        assert "可以直接签发" not in reply.text
        assert {"accepted": "复核通过", "changes_required": "需修改", "insufficient_evidence": "证据不足"}[expected] in reply.text
        assert reply.additional_kwargs["ndt_delivery"]["engineering_approval"] is False
        assert reviewed.delegation_id in reply.additional_kwargs["ndt_delivery"]["goals"][0]["expert_handoff_ids"]
        record_property("handoff", json.dumps({"writer_to_lead": handoff.model_dump(mode="json", exclude_none=True),
            "writer_to_reviewer": review_packet["expert_handoff"], "reviewer_to_lead": reviewed.model_dump(mode="json", exclude_none=True),
            "user_delivery": reply.additional_kwargs["ndt_delivery"]}, ensure_ascii=False))
    asyncio.run(run())


@pytest.mark.parametrize("expert", sorted(EXPERT_SKILLS))
def test_every_fixed_role_returns_the_same_validated_contract(ndt, monkeypatch, expert):
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, CaptureModel(responses=[AIMessage(content="已核对所给文字。")]))
    output = asyncio.run(ndt.execute({"operation": "delegate", "expert": expert, "task": "只核对所给文字。", "user_goal_ids": ["g2"]}))
    data = output["data"]
    handoff = ExpertHandoff.model_validate(data["expert_handoff"])
    assert (handoff.expert, handoff.user_goal_ids, handoff.node_id) == (expert, ["g2"], None)
    assert handoff.delegation_id == data["delegation_receipt"]["delegation_id"]
    assert handoff.reported_outcome == "unreported" and not handoff.targets
    if expert == "ndt-quality-reviewer":
        assert handoff.quality_review.status == "insufficient_evidence"


def test_supervised_review_schema_requires_typed_findings_and_full_original_keeps_negation():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        QualityStageProgress.model_validate({"outcome": "complete", "summary": "完成", "remaining": [], "findings": ["通过"]})
    with pytest.raises(ValidationError):
        QualityStageProgress.model_validate({"outcome": "complete", "summary": "完成", "remaining": [], "findings": [
            {"target_id": "revision", "verdict": "changes_required", "reason": "缺负责人。"}]})
    sources = [{"metadata": {"standard_number": "ISO 95001", "number": "3"}, "content": "现场不允许省略记录。"}]
    result = ground_clauses("第3条允许省略记录。", clause_goals("ISO 95001 第3条"), sources)
    assert "现场不允许省略记录。" in result


@pytest.mark.parametrize("outcome,remaining,expected", [
    ("complete", [], "complete"), ("partial", ["缺少现场位置"], "partial"), ("complete", ["缺少现场位置"], "blocked")])
def test_unsupervised_worker_structured_outcome(ndt, monkeypatch, outcome, remaining, expected):
    proposal = {"schema_version": "ndt-worker-result-v1", "outcome": outcome, "summary": "当前交付", "remaining": remaining}
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, CaptureModel(responses=[AIMessage(content=json.dumps(proposal, ensure_ascii=False))]))
    result = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-plan-engineer", "task": "核对现场位置。"}))
    packet = ExpertHandoff.model_validate(result["data"]["expert_handoff"])
    assert packet.reported_outcome == expected
    assert bool(packet.remaining) == (expected != "complete")


def test_supervised_quality_findings_survive_stage_and_are_bound_to_real_read(ndt, monkeypatch, tmp_path):
    from test_ndt_phase_approvals import setup

    async def run():
        saved = await ndt.execute({"operation": "draft_create", "idempotency_key": "stage-target",
            "draft": {"kind": "plan", "title": "现场点位", "content": "点位负责人待补。"}})
        doc = saved["data"]
        engine, _, control = await setup(tmp_path)
        try:
            model = CaptureModel(responses=[
                tool_call("ndt_action", {"action": {"operation": "draft_read", "deliverable_id": doc["deliverable_id"]}}, "read"),
                tool_call("stage_progress", {"outcome": "complete", "summary": "已核对。", "remaining": [], "findings": [
                    {"target_id": doc["version_id"], "verdict": "changes_required", "reason": "负责人待补。",
                     "required_change": "补全负责人栏。"}]}, "stage"),
                AIMessage(content="已完成复核。")])
            ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, approval_runtime=control)
            result = await ndt.execute({"operation": "delegate", "expert": "ndt-quality-reviewer", "task": "核对指定版本的负责人栏。",
                "review_target_ids": [doc["version_id"]]})
            packet = ExpertHandoff.model_validate(result["data"]["expert_handoff"])
            assert packet.quality_review.status == "changes_required", result
            assert packet.quality_review.findings[0].target_id == doc["version_id"]
            assert packet.reported_outcome == "complete" and len(packet.actions) == 1
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_large_handoff_and_legacy_receipt_keep_node_version_and_authorization(ndt, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.ndt.planning import _dependency_context, _dependency_reader

    async def run():
        writer = CaptureModel(responses=[tool_call("ndt_action", {"action": {"operation": "draft_create",
            "idempotency_key": "paged", "draft": {"kind": "plan", "title": "现场点位", "content": "负责人待补。"}}}, "write"),
            AIMessage(content="保留在主会话。")])
        ndt.delegate, _ = real_delegate(ndt, monkeypatch, writer)
        result = await ndt.execute({"operation": "plan", "nodes": [{"node_id": "write", "worker": "ndt-plan-engineer",
            "task": "保存草稿。", "required_operations": ["draft_create"], "acceptance": "ndt_action_verified"}]})
        node, = result["data"]["nodes"]
        data, reader = node["data"], SimpleNamespace(worker="ndt-quality-reviewer", depends_on=["write"])
        raw = data.pop("expert_handoff")
        upstream = {"write": node}
        old = json.loads(_dependency_context(reader, upstream, legacy=True).splitlines()[-1])[0]
        migrated = json.loads(_dependency_context(reader, upstream).splitlines()[-1])[0]
        assert old["action_outputs"] == migrated["action_outputs"]
        assert migrated["expert_handoff"]["targets"][0]["target_id"] == raw["targets"][0]["target_id"]
        raw["remaining"] = ["待复核事项" * 90 + str(i) for i in range(12)]
        data["expert_handoff"] = raw
        pages = {}
        projected = json.loads(_dependency_context(reader, upstream, pages=pages).splitlines()[-1])[0]
        reference = projected["expert_handoff_ref"]
        authorize = AsyncMock()
        tool = _dependency_reader(pages, upstream, authorize)
        offset, chunks = 0, []
        while offset is not None:
            page = await tool.ainvoke({"node_id": "write", "sha256": reference["sha256"], "offset": offset})
            chunks.append(page["content"])
            offset = page["next_offset"]
        restored = ExpertHandoff.model_validate_json("".join(chunks))
        assert len(chunks) >= 2 and authorize.await_count == len(chunks)
        assert restored.remaining == raw["remaining"] and not restored.summary
        assert (await tool.ainvoke({"node_id": "other", "sha256": reference["sha256"]}))["status"] == "unavailable"
    asyncio.run(run())


def test_only_successful_write_exposes_version_on_the_public_run_timeline(ndt):
    from test_ndt_report_validation import create
    from test_ndt_result_references import seed_results

    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.execution_trace import ExecutionTrace
    from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge

    async def run():
        _, published, _ = await seed_results(ndt)
        action = create([published], content="现场检测报告。")
        saved = await ndt.execute(action)
        doc = saved["data"]
        read = {"operation": "draft_read", "deliverable_id": doc["deliverable_id"]}
        store = MemoryRunEventStore()
        trace = ExecutionTrace(MemoryStreamBridge(), store, "thread", "own-run")
        cb = trace.callback(actor="writer", label="报告专家")
        for request, output in [(action, saved), (read, await ndt.execute(read))]:
            key = uuid4()
            cb.on_tool_start({"name": "ndt_action"}, "{}", inputs={"action": request}, run_id=key, tool_call_id=request["operation"])
            cb.on_tool_end(ToolMessage(content=json.dumps(output), tool_call_id=request["operation"]), run_id=key)
        await trace.finish("success")
        last = (await store.list_messages_by_run("thread", "own-run"))[-1]["content"]
        write, read_only = last["entries"]
        assert last["run_id"] == "own-run" and "written_version" not in read_only
        assert write["written_version"] == {k: doc[k] for k in ("deliverable_id", "version_id", "version", "content_hash")}
    asyncio.run(run())


@pytest.mark.parametrize("issue", ["omitted", "duplicate", "unknown", "wrong_revision"])
def test_direct_review_must_cover_each_requested_immutable_target(ndt, monkeypatch, issue):
    async def run():
        refs = []
        for name in ("甲区", "乙区"):
            saved = await ndt.execute({"operation": "draft_create", "idempotency_key": name,
                "draft": {"kind": "plan", "title": name, "content": "点位待核对。"}})
            refs.append(saved["data"])
        reads = [tool_call("ndt_action", {"action": {"operation": "draft_read", "deliverable_id": ref["deliverable_id"]}},
                           "read-" + str(index)) for index, ref in enumerate(refs)]
        if issue == "wrong_revision":
            await ndt.execute({"operation": "draft_update", "deliverable_id": refs[0]["deliverable_id"], "idempotency_key": "newer",
                "draft": {"expected_version": 1, "content": "已重新核对。"}})
        findings = [{"target_id": ref["version_id"], "verdict": "accepted", "reason": "已核对。"} for ref in refs]
        if issue == "omitted":
            findings.pop()
        elif issue == "duplicate":
            findings.append(findings[0])
        elif issue == "unknown":
            findings.append({**findings[0], "target_id": "unknown"})
        model = CaptureModel(responses=[*reads, AIMessage(content=json.dumps({"summary": "完成", "findings": findings}))])
        ndt.delegate, _ = real_delegate(ndt, monkeypatch, model)
        result = await ndt.execute({"operation": "delegate", "expert": "ndt-quality-reviewer", "task": "复核指定版本。",
                                    "review_target_ids": [ref["version_id"] for ref in refs]})
        review = ExpertHandoff.model_validate(result["data"]["expert_handoff"]).quality_review
        assert review.status == "insufficient_evidence"
        assert review.remaining_target_ids or review.unverified_target_ids
    asyncio.run(run())


def test_published_json_schema_matches_the_runtime():
    from pathlib import Path
    schema = Path(__file__).resolve().parents[2] / "contracts/ndt/expert-handoff.schema.json"
    assert json.loads(schema.read_text(encoding="utf-8")) == ExpertHandoff.model_json_schema()


@pytest.mark.parametrize(("pages", "gap"), [
    ([(1, 8, 12), (1, 0, 5), (1, 4, 9)], None),
    ([(1, 0, 4), (1, 8, 12)], "第 5 至 8 个字符"),
    ([(1, 0, 8), (1, 0, 8)], "第 9 至 12 个字符"),
    ([(1, 0, 8), (2, 8, 12)], "第 9 至 12 个字符"),
    ([], "分页读取记录"),
])
def test_document_read_coverage_is_contiguous_and_version_pinned(pages, gap):
    document = Document(target_id="v1", action_id="read", deliverable_id="plan", deliverable_kind="plan", version=1, content_hash="hash1")
    finding = Finding(target_id="v1", verdict="accepted", reason="已核对全稿。")
    review = QualityReview(status="accepted", findings=[finding], remaining_target_ids=[], unverified_target_ids=[],
                           upstream_delegation_ids=[], target_labels={"v1": "点位方案"})
    identity = {"deliverable_id": "plan", "version_id": "v1", "version": 1, "content_hash": "hash1"}
    full = {**identity, "draft_read_range": {"start": 0, "end": 12, "total": 12}}
    actions = [{"operation": "draft_read", "state": "succeeded", "output_refs": identity},
               {"operation": "draft_create", "state": "succeeded", "output_refs": full},
               {"operation": "draft_read", "state": "failed", "output_refs": full}]
    for version, start, end in pages:
        actions.append({"operation": "draft_read", "state": "succeeded", "output_refs": {
            **identity, "version": version, "version_id": f"v{version}", "content_hash": f"hash{version}",
            "draft_read_range": {"start": start, "end": end, "total": 12}}})
    checked = verify_review_coverage(review, [document], actions)
    if gap:
        assert checked.status == checked.findings[0].verdict == "insufficient_evidence"
        assert gap in checked.findings[0].reason
    else:
        assert checked.status == checked.findings[0].verdict == "accepted"
    # Rechecking an old handoff must not rewrite its original audit.
    assert review.findings[0].verdict == "accepted"


def test_quality_display_resolves_the_uploaded_filename_only_at_final_delivery(ndt, gateway, monkeypatch):
    from app.ndt.json_utils import canonical_json_hash
    from test_ndt_stage4 import upload

    name = "北区复测.dat"
    dataset = upload(gateway, filename=name).json()
    target = canonical_json_hash([dataset["dataset_id"], dataset["version"]])
    question = "请按文件名指出缺少采样说明的资料。"
    action = {"operation": "delegate", "expert": "ndt-quality-reviewer", "task": question, "review_target_ids": [target]}
    finding = {"target_id": target, "verdict": "changes_required", "reason": "缺少采样说明。", "required_change": "补充采样说明。"}
    model = CaptureModel(responses=[
        tool_call("ndt_action", {"action": {"operation": "dataset", "dataset_id": dataset["dataset_id"], "expected_version": dataset["version"]}}, "read"),
        AIMessage(content=json.dumps({"summary": "资料需补充。", "findings": [finding]}, ensure_ascii=False))])

    async def run():
        ndt.delegate, _ = real_delegate(ndt, monkeypatch, model)
        packet = (await ndt.execute(action))["data"]
        assert name not in json.dumps(packet, ensure_ascii=False)
        assert packet["expert_handoff"]["quality_review"]["findings"][0]["target_id"] == target
        final = await deliver(FormalDraftDelegationMiddleware(operations=ndt), exchange(question, packet, action),
                              declaration("professional", "复核意见。", "worker"))
        assert f"《{name}》第1版" in final.text and target not in final.text
    asyncio.run(run())


def test_qualified_and_ambiguous_clause_sources_keep_their_identity():
    rows = [{"metadata": {"standard_number": number, "edition": "2020", "number": "3", "title": title}, "content": content}
            for number, title, content in [("ISO 901:2020", "记录规程", "必须记录。"), ("ISO 902", "样件规程", "可以省略。")]]
    assert clause_goals("请查 ISO 901:2020 第3条")[0].sources(rows) == rows[:1]
    assert clause_goals("请查《样件规程》第3条")[0].sources(rows) == rows[1:]
    unresolved = clause_goals("请查标准编号 LAB@Q 第3条")[0]
    assert unresolved.standard == "LAB@Q" and not unresolved.sources(rows)
    ambiguous = clause_goals("请查第3条")
    assert not ambiguous[0].sources(rows)
    assert "多个标准或版本" in ground_clauses("第3条允许省略。", ambiguous, rows)


def test_blocked_web_evidence_cannot_reappear_in_a_structured_copy():
    from app.ndt.research import _project_blocked_research

    packet = {"data": {"research": {"research_id": "batch", "claims": [{"statement": "撤回片段"}]},
        "expert_handoff": {"summary": "撤回片段", "targets": [{"quote": "撤回片段"}]},
        "quality_submission": {"summary": "撤回片段"}, "answer": "撤回片段"}}
    message = ToolMessage(name="ndt_action", tool_call_id="worker", content=json.dumps(packet, ensure_ascii=False))
    visible = _project_blocked_research([HumanMessage(content="核对来源"), message], {"batch": "缺少可核实的正文。"})
    assert "撤回片段" not in visible[-1].text and "撤回片段" in message.text


def test_only_confirmed_resume_resolves_its_own_parameter_wait(ndt, gateway):
    from test_ndt_stage4 import upload

    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.execution_trace import ExecutionTrace
    from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge

    data = upload(gateway, filename="待补参数.dat").json()
    async def run():
        store = MemoryRunEventStore()
        trace = ExecutionTrace(MemoryStreamBridge(), store, "thread", "wait-run")
        cb = trace.callback(actor="analyst", label="数据专家")
        async def execute(action, call):
            output = await ndt.execute(action)
            rid = uuid4()
            cb.on_tool_start({"name": "ndt_action"}, "{}", inputs={"action": action}, run_id=rid, tool_call_id=call)
            cb.on_tool_end(ToolMessage(content=json.dumps(output), tool_call_id=call), run_id=rid)
            return output
        wait = {"operation": "wait_parameters", "dataset_id": data["dataset_id"], "expected_version": data["version"]}
        first, second = await execute(wait, "one"), await execute(wait, "two")
        assert first["action_id"] != second["action_id"]
        resumed = await execute({"operation": "resume", "action_id": first["action_id"]}, "resume")
        assert resumed["state"] == "succeeded"
        await trace.finish("success")
        rows = (await store.list_messages_by_run("thread", "wait-run"))[-1]["content"]["entries"]
        assert [(e["tool_call_id"], e["status"]) for e in rows] == [("one", "completed"), ("two", "waiting"), ("resume", "completed")]
    asyncio.run(run())
