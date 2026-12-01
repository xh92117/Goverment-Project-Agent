import asyncio
from types import SimpleNamespace

import pytest
from test_ndt_phase_approvals import setup

from app.ndt.approval_store import ApprovalStopped
from app.ndt.approvals import ApprovalMiddleware


def test_committed_stop_rejects_late_sibling_proposals_and_releases_waiters(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            a, b, c = [await control.child(key=key, assignment="继续原任务", tools=[]) for key in ("a", "b", "c")]
            first, sibling = [await ApprovalMiddleware(control, child=child)._stage_proposal("phase_budget") for child in (a, b)]
            decision = await store.decide(first["approval_id"], revision=first["revision"],
                                          option_id="stop", idempotency_key="stop-run")
            late = await ApprovalMiddleware(control, child=c)._stage_proposal("phase_budget")
            assert late == decision
            assert await control.resolve(sibling) == "stop"
            assert (await store.snapshot())["runtime"]["stopped"]
            assert {row["phase_id"]: row["state"] for row in await store.list()} == {
                a.phase_id: "decided", b.phase_id: "cancelled",
            }
            with pytest.raises(ApprovalStopped):
                await store.replace_pending(sibling, sibling["proposal"])
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_parallel_proposal_and_stop_leave_no_pending_approval(tmp_path):
    async def run():
        engine, store, _ = await setup(tmp_path)
        proposal = {"options": [{"id": "stop"}]}
        try:
            first = await store.create("expert-a", proposal)
            results = await asyncio.gather(
                store.create("expert-b", proposal),
                store.decide(first["approval_id"], revision=first["revision"],
                             option_id="stop", idempotency_key="stop-run"),
                return_exceptions=True,
            )
            assert not isinstance(results[1], BaseException)
            assert isinstance(results[0], (dict, ApprovalStopped))
            assert await store.stop_decision() == results[1]
            assert all(row["state"] != "pending" for row in await store.list())
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_stop_summary_keeps_verified_findings_and_reports_unknown_effects():
    evidence = SimpleNamespace(delivery_evidence=lambda: [{"supported": [
        {"statement": "已复核的公开信息", "url": "https://example.com/source"},
    ]}])
    control = SimpleNamespace(research=evidence, state={"children": {"expert": {
        "response": {"answer": "未通过审查的子智能体结论"},
        "stage_report": {"outcome": "blocked", "remaining": ["缺少检测记录"]},
        "trace": [{"state": "succeeded", "operation": "draft_create", "output_refs": {"deliverable_id": "saved"}},
                  {"state": "interrupted", "operation": "draft_update", "output_refs": {"effect_status": "unknown"}}],
    }}})
    summary = ApprovalMiddleware(control)._partial_answer()
    assert "未通过审查的子智能体结论" not in summary
    assert "https://example.com/source" in summary
    assert "缺少检测记录" not in summary and "有子任务尚未完成" in summary
    assert "已保存的成果可在项目成果区查看：saved" in summary
    assert "部分已启动操作的实际结果仍需核验。" in summary
