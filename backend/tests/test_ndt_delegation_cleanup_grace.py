"""Offline cancellation grace and unknown-effect recovery boundaries."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from test_ndt_orchestration import config
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import agent, experts
from app.ndt.approval_store import ApprovalStore
from app.ndt.approvals import ApprovalRuntime
from app.ndt.delegation import DelegationExecutionError


def test_joined_worker_failure_settles_saved_child_without_graph_completion(ndt, monkeypatch, tmp_path):
    class DisconnectedModel(CaptureModel):
        def _generate(self, messages, *args, **kwargs):
            self.captured.append(list(messages))
            raise ConnectionError("connection interrupted")

    async def run():
        cfg = config()
        cfg.database.backend = "sqlite"
        cfg.subagents.approvals.enabled = True
        monkeypatch.setenv("AGENT_BASE_DB_PATH", str(tmp_path / "interrupted.db"))
        store = ApprovalStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id, run_id="interrupted")
        control = ApprovalRuntime(store, config={"context": {"thread_id": ndt.thread_id, "project_id": ndt.project_id}}, app_config=cfg)
        await control.initialize()
        model = DisconnectedModel(responses=[])
        delegate, _ = real_delegate(ndt, monkeypatch, model, approval_runtime=control)
        runtime = SimpleNamespace(tool_call_id="lost-connection", state={}, context={})
        with pytest.raises(DelegationExecutionError) as failure:
            await delegate("temporary", "Review the provided summary", role="reviewer", runtime=runtime)
        assert model.captured
        assert failure.value.receipt["execution_status"] == "failed"
        child = (await store.snapshot())["runtime"]["children"][failure.value.receipt["delegation_id"]]
        assert child["status"] == "failed"
        assert child["failure_reason"] == "worker_failed"
        assert not child.get("cleanup_incomplete") and "response" not in child

    asyncio.run(run())


@pytest.mark.parametrize("user_cancel", [False, True], ids=["timeout", "cancel"])
def test_parent_exits_bounded_cleanup_and_blocks_saved_phase_retry(ndt, monkeypatch, user_cancel):
    _, module = real_delegate(ndt, monkeypatch, CaptureModel(responses=[AIMessage(content="unused")]))
    scheduler = ThreadPoolExecutor(max_workers=1)
    gate = module._ProcessSubagentCapacityGate()
    monkeypatch.setattr(module, "_scheduler_pool", scheduler)
    monkeypatch.setattr(module, "_process_capacity_gate", gate)
    monkeypatch.setattr(module, "CANCELLATION_GRACE_SECONDS", 0.05)
    entered, release = threading.Event(), threading.Event()
    holders, usage = [], []
    known = {"source_run_id": "known", "model_name": "test", "input_tokens": 3, "output_tokens": 1, "total_tokens": 4}
    late = {"source_run_id": "late", "model_name": "test", "input_tokens": 5, "output_tokens": 2, "total_tokens": 7}

    async def stubborn(self, task, result):
        holders.append(result)
        rows = [known]
        result._usage_collector = SimpleNamespace(snapshot_records=lambda: list(rows),
            snapshot_call_stats=lambda: {"model_attempts": 2, "model_responses": len(rows), "model_errors": 0,
                                         "unknown_usage_calls": 2 - len(rows)})
        entered.set()
        try:
            while not release.is_set():
                try:
                    await asyncio.sleep(0.005)
                except asyncio.CancelledError:
                    pass
            rows.append(late)
            result.try_set_terminal(module.SubagentStatus.COMPLETED, result="late result")
            return result
        finally:
            result.snapshot_usage()

    monkeypatch.setattr(module.SubagentExecutor, "_aexecute", stubborn)

    async def run():
        cfg = config()
        cfg.subagents.timeout_seconds = 1
        cfg.subagents.max_concurrent_subagents = 1
        cfg.subagents.approvals.enabled = True
        store = ApprovalStore(ndt.sf, owner=ndt.owner, thread_id="cleanup-parent", project_id="", run_id="cleanup-run")
        control = ApprovalRuntime(store, config={"context": {"thread_id": "cleanup-parent", "project_id": ""}}, app_config=cfg)
        await control.initialize()

        def make(control):
            return experts.make_delegate(None, prompts={}, app_config=cfg, model_name="test", middleware=agent.NdtScopeMiddleware,
                owner=ndt.owner, thread_id="cleanup-parent", approval_runtime=control)

        runtime = SimpleNamespace(config={"callbacks": [SimpleNamespace(record_external_llm_usage_records=usage.extend)]}, tool_call_id="same-phase")
        delegate = make(control)
        pending = asyncio.create_task(delegate("temporary", "Blocked operation", role="worker", runtime=runtime))
        try:
            async with asyncio.timeout(3):
                while not entered.is_set():
                    await asyncio.sleep(0.005)
            before = time.monotonic()
            if user_cancel:
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(pending, 1)
                assert time.monotonic() - before < 1
            else:
                with pytest.raises(DelegationExecutionError) as failure:
                    await asyncio.wait_for(pending, 3)
                assert failure.value.receipt["execution_status"] == "failed"
                assert failure.value.receipt["cleanup_incomplete"]
                assert failure.value.receipt["usage"]["complete"] is False
            first = holders[0]
            assert first.cleanup_incomplete and not first.execution_finished.is_set()
            first._scheduler_future.result(timeout=1)
            assert gate.active == 1
            assert first.result is None
            assert [row["source_run_id"] for row in usage] == ["known"]
            saved = await store.snapshot()
            child = next(iter(saved["runtime"]["children"].values()))
            assert child["cleanup_incomplete"] and child["effect_status"] == "unknown"
            assert "resume_mode" not in child
            restored = ApprovalRuntime(store, config=saved["config"], app_config=cfg, saved=saved["runtime"])
            with pytest.raises(RuntimeError, match="verify unknown effects"):
                await make(restored)("temporary", "Blocked operation", role="worker", runtime=runtime)
            assert len(holders) == 1
            release.set()
            async with asyncio.timeout(2):
                while not first.execution_finished.is_set() or len(usage) != 2:
                    await asyncio.sleep(0.005)
            assert gate.active == 0 and first.result is None
            assert [row["source_run_id"] for row in usage] == ["known", "late"]
            assert first.status is (module.SubagentStatus.CANCELLED if user_cancel else module.SubagentStatus.TIMED_OUT)
        finally:
            release.set()
            if holders:
                async with asyncio.timeout(2):
                    while not holders[0].execution_finished.is_set():
                        await asyncio.sleep(0.005)
                module.cleanup_background_task(holders[0].task_id)

    try:
        asyncio.run(run())
    finally:
        release.set()
        scheduler.shutdown(wait=True, cancel_futures=True)
