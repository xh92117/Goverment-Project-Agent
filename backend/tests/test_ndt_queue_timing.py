"""Offline queue boundaries and durable NDT receipt timing."""

import asyncio
import copy
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

from app.ndt import worker_runner
import pytest
from langchain_core.messages import AIMessage
from pydantic import Field
from test_ndt_orchestration import config as app_config
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import agent, experts
from app.ndt.approval_store import ApprovalStore
from app.ndt.approvals import ApprovalRuntime
from deerflow.config.runtime_paths import project_root
from deerflow.subagents.config import SubagentConfig


async def wait_event(event):
    assert await asyncio.to_thread(event.wait, 5)


@pytest.mark.parametrize("queue", ["scheduler", "capacity", "loop"])
@pytest.mark.parametrize("cancel", [False, True], ids=["execute", "cancel_before_start"])
def test_actual_execution_timestamp_starts_after_every_queue(ndt, monkeypatch, queue, cancel):
    _, module = real_delegate(ndt, monkeypatch, CaptureModel(responses=[AIMessage(content="unused")]))
    pool = ThreadPoolExecutor(max_workers=1)
    gate = module._ProcessSubagentCapacityGate()
    monkeypatch.setattr(module, "_scheduler_pool", pool)
    monkeypatch.setattr(module, "_process_capacity_gate", gate)
    executor = module.SubagentExecutor(SubagentConfig(name="timing", description="Timing", model="test", timeout_seconds=30),
                                      [], app_config=app_config(), thread_id="timing")
    blocker_entered, unblock, called, finish = (threading.Event() for _ in range(4))
    invocation_times = []
    capacity_held = False
    task_id = None

    async def execute(task, result):
        invocation_times.append(time.monotonic())
        called.set()
        assert await asyncio.to_thread(finish.wait, 5)
        result.try_set_terminal(module.SubagentStatus.COMPLETED, result="delivery")
        return result

    monkeypatch.setattr(executor, "_aexecute", execute)

    def block():
        blocker_entered.set()
        assert unblock.wait(5)

    try:
        if queue == "scheduler":
            pool.submit(block)
            assert blocker_entered.wait(5)
        elif queue == "capacity":
            assert gate.acquire(1, threading.Event())
            capacity_held = True
            original_acquire = gate.acquire

            def acquire(limit, cancel_event, **kwargs):
                blocker_entered.set()
                return original_acquire(1, cancel_event, **kwargs)

            monkeypatch.setattr(gate, "acquire", acquire)
        else:
            module._get_isolated_subagent_loop().call_soon_threadsafe(block)
            assert blocker_entered.wait(5)
            original_submit = module._submit_to_isolated_loop_in_context
            submitted_to_loop = threading.Event()

            def submit(*args):
                future = original_submit(*args)
                submitted_to_loop.set()
                return future

            monkeypatch.setattr(module, "_submit_to_isolated_loop_in_context", submit)

        before_submit = time.monotonic()
        task_id = executor.execute_async("Deliver", task_id=f"queue-{queue}-{cancel}")
        result = module.get_background_task_result(task_id)
        assert before_submit <= result.submitted_monotonic <= time.monotonic()
        if queue == "capacity":
            assert blocker_entered.wait(5)
        elif queue == "loop":
            assert submitted_to_loop.wait(5)
            assert result.started_at is not None  # Preserve the legacy RUNNING timestamp.
        assert result.execution_started_monotonic is None and not called.is_set()

        if cancel:
            module.request_cancel_background_task(task_id)
            if queue != "loop":
                assert result.execution_finished.wait(5)
        release_time = time.monotonic()
        if capacity_held:
            gate.release()
            capacity_held = False
        unblock.set()
        if not cancel:
            assert called.wait(5)
            assert result.submitted_monotonic <= release_time <= result.execution_started_monotonic <= invocation_times[0]
        finish.set()
        assert result.execution_finished.wait(5)
        if result._scheduler_future.cancelled():
            assert cancel and queue == "scheduler"
        else:
            result._scheduler_future.result(timeout=5)
        if cancel:
            assert result.status is module.SubagentStatus.CANCELLED
            assert result.execution_started_monotonic is None and not invocation_times
        else:
            assert result.status is module.SubagentStatus.COMPLETED
        assert gate.active == 0
    finally:
        unblock.set()
        finish.set()
        if capacity_held:
            gate.release()
        pool.shutdown(wait=True, cancel_futures=True)
        if task_id:
            module.cleanup_background_task(task_id)


@pytest.mark.parametrize("admitted", [True, False], ids=["full_execution_after_queue", "queue_expiry_prevents_start"])
def test_independent_queue_and_execution_deadlines(ndt, monkeypatch, admitted):
    _, module = real_delegate(ndt, monkeypatch, CaptureModel(responses=[AIMessage(content="unused")]))
    entered, release, submitted = (threading.Event() for _ in range(3))
    calls = []
    pool = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(module, "_scheduler_pool", pool)
    monkeypatch.setattr(module, "_process_capacity_gate", module._ProcessSubagentCapacityGate())
    clock = [100.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    executor = module.SubagentExecutor(
        SubagentConfig(name="timing", description="Timing", model="test", timeout_seconds=3), [], app_config=app_config())

    def block_loop():
        entered.set()
        assert release.wait(5)

    original_submit = module._submit_to_isolated_loop_in_context

    def submit(*args):
        future = original_submit(*args)
        wait = future.result

        def wait_for_execution(*args, **kwargs):
            submitted.set()
            return wait(*args, **kwargs)

        future.result = wait_for_execution
        return future

    async def execute(task, result):
        calls.append(result.execution_started_monotonic)
        result.try_set_terminal(module.SubagentStatus.COMPLETED, result="delivery")
        return result

    monkeypatch.setattr(module, "_submit_to_isolated_loop_in_context", submit)
    monkeypatch.setattr(executor, "_aexecute", execute)
    module._get_isolated_subagent_loop().call_soon_threadsafe(block_loop)
    assert entered.wait(5)
    task_id = executor.execute_async("Deliver", queue_deadline=110 if admitted else 104)
    result = module.get_background_task_result(task_id)
    try:
        assert submitted.wait(5)
        clock[0] = 105.0
        if admitted:
            # Give the scheduler enough time to observe the expired legacy execution window.
            assert not result.cancel_event.wait(0.2)
        else:
            assert result.cancel_event.wait(2)
        assert result.execution_started_monotonic is None
        release.set()
        assert result.execution_finished.wait(5)
        assert result.status is (module.SubagentStatus.COMPLETED if admitted else module.SubagentStatus.TIMED_OUT)
        assert result.queue_timed_out is not admitted
        assert calls == ([105.0] if admitted else [])
    finally:
        release.set()
        pool.shutdown(wait=True, cancel_futures=True)
        module.cleanup_background_task(task_id)


class GatedModel(CaptureModel):
    entered: Any = Field(default=None)
    release: Any = Field(default=None)

    async def _agenerate(self, messages, **kwargs):
        self.entered.set()
        assert await asyncio.to_thread(self.release.wait, 5)
        return self._generate(messages, **kwargs)


def delegate_for(ndt, cfg, *, control=None):
    return experts.make_delegate(None, prompts=experts.load_expert_prompts(project_root() / "configs/ndt.experts.yaml"),
                                 app_config=cfg, model_name="test", middleware=agent.NdtScopeMiddleware,
                                 owner=ndt.owner, thread_id="timing-parent", approval_runtime=control)


def timing_fixture(ndt, monkeypatch, responses):
    model = GatedModel(responses=responses, entered=threading.Event(), release=threading.Event())
    _, module = real_delegate(ndt, monkeypatch, model)
    pool = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(module, "_scheduler_pool", pool)
    monkeypatch.setattr(module, "_process_capacity_gate", module._ProcessSubagentCapacityGate())
    clock = [100.0]
    # Replace only these modules' clock references; asyncio and authorization
    # deadlines continue to use the real monotonic clock.
    local_clock = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(module, "time", local_clock)
    monkeypatch.setattr(worker_runner, "time", local_clock)
    published = threading.Event()
    holders = []
    original_execute = module.SubagentExecutor.execute_async
    original_cleanup = worker_runner.cleanup_background_task

    def execute(self, *args, **kwargs):
        task_id = original_execute(self, *args, **kwargs)
        holders.append(module.get_background_task_result(task_id))
        published.set()
        return task_id

    def cleanup(task_id):
        clock[0] += 5
        return original_cleanup(task_id)

    monkeypatch.setattr(module.SubagentExecutor, "execute_async", execute)
    monkeypatch.setattr(worker_runner, "cleanup_background_task", cleanup)

    async def segment(delegate, base):
        occupied, release_queue = threading.Event(), threading.Event()

        def occupy():
            occupied.set()
            assert release_queue.wait(5)

        occupancy = pool.submit(occupy)
        await wait_event(occupied)
        model.entered.clear()
        model.release.clear()
        published.clear()
        clock[0] = base
        pending = asyncio.create_task(delegate("temporary", "Complete the original delivery", role="editor"))
        try:
            await wait_event(published)
            assert holders[-1].submitted_monotonic == base
            assert holders[-1].execution_started_monotonic is None
            clock[0] = base + 30
            release_queue.set()
            await wait_event(model.entered)
            assert holders[-1].execution_started_monotonic == base + 30
            clock[0] = base + 80
            model.release.set()
            async with asyncio.timeout(10):
                return await pending
        finally:
            release_queue.set()
            model.release.set()
            occupancy.result(timeout=5)

    return pool, segment


def assert_timing(timing):
    assert all(isinstance(value, int) and value >= 0 for value in timing.values())
    assert timing["queue"] + timing["execution"] + timing["cleanup"] == timing["elapsed"]


def test_real_ndt_receipt_excludes_scheduler_queue_from_execution(ndt, monkeypatch):
    pool, segment = timing_fixture(ndt, monkeypatch, [AIMessage(content="Delivery completed")])

    async def check():
        result = await segment(delegate_for(ndt, app_config()), 100)
        assert result["execution_status"] == "completed"
        timing = result["delegation_receipt"]["timing_ms"]
        assert timing == {"queue": 30000, "execution": 50000, "cleanup": 5000, "elapsed": 85000}
        assert_timing(timing)

    try:
        asyncio.run(check())
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


@pytest.mark.parametrize("legacy", [False, True], ids=["full_timing_checkpoint", "legacy_execution_only"])
def test_restored_stage_accumulates_all_timing_components(ndt, tmp_path, monkeypatch, legacy):
    from test_ndt_phase_approvals import approval_reviewer

    responses = [
        AIMessage(content="", tool_calls=[{"name": "stage_progress", "args": {"outcome": "partial", "summary": "First portion saved", "remaining": ["Complete delivery"]}, "id": "partial"}]),
        AIMessage(content="First portion saved"),
        AIMessage(content="", tool_calls=[{"name": "stage_progress", "args": {"outcome": "complete", "summary": "Delivery completed", "remaining": []}, "id": "complete"}]),
        AIMessage(content="Delivery completed"),
    ]
    pool, segment = timing_fixture(ndt, monkeypatch, responses)

    async def check():
        cfg = app_config()
        cfg.database.backend = "sqlite"
        cfg.subagents.approvals.enabled = True
        monkeypatch.setenv("AGENT_BASE_DB_PATH", str(tmp_path / "timing-checkpoints.db"))
        store = ApprovalStore(ndt.sf, owner=ndt.owner, thread_id="timing-parent", project_id="", run_id="timing-run")
        control = ApprovalRuntime(store, config={"context": {"thread_id": "timing-parent", "project_id": ""}}, app_config=cfg)
        control.lead_model = approval_reviewer()
        await control.initialize()
        first = await segment(delegate_for(ndt, cfg, control=control), 100)
        assert first["execution_status"] == "waiting_approval"
        first_timing = first["delegation_receipt"]["timing_ms"]
        assert first_timing == {"queue": 30000, "execution": 50000, "cleanup": 5000, "elapsed": 85000}
        assert_timing(first_timing)
        saved = await store.snapshot()
        child = next(iter(saved["runtime"]["children"].values()))
        assert child["timing_ms"] == first_timing and child["execution_ms"] == first_timing["execution"]
        if legacy:
            child.pop("timing_ms")
            await store.save(config=saved["config"], runtime=saved["runtime"], state="waiting_approval")
        row = control.pending()[0]
        await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="continue-timing")
        restored = ApprovalRuntime(store, config=saved["config"], app_config=cfg, saved=copy.deepcopy(saved["runtime"]))
        restored.lead_model = control.lead_model
        await restored.refresh()
        second = await segment(delegate_for(ndt, cfg, control=restored), 1000)
        assert second["execution_status"] == "completed"
        total = second["delegation_receipt"]["timing_ms"]
        expected = ({"queue": 30000, "execution": 100000, "cleanup": 5000, "elapsed": 135000} if legacy else
                    {"queue": 60000, "execution": 100000, "cleanup": 10000, "elapsed": 170000})
        assert total == expected
        assert_timing(total)
        persisted = await store.snapshot()
        final_child = next(iter(persisted["runtime"]["children"].values()))
        assert final_child["timing_ms"] == total and final_child["execution_ms"] == total["execution"]
        assert final_child["stage"] == 2

    try:
        asyncio.run(check())
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
