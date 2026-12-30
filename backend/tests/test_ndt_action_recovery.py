"""Durable action claims and request-local cache admission across real threads."""

import asyncio
import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from langgraph.errors import GraphBubbleUp
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from app.ndt.worker_context import WorkerExecutionContext
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage4 import upload
from test_ndt_stage7 import ndt as ndt

from app.ndt.approvals import digest
from app.ndt.delegation import DelegationState, DelegationTrace
from app.ndt.models import NdtActionRow
from app.ndt.planning import execute_plan
from app.ndt.tools import ActionInput, NdtTools, PlanNode, recover_running_actions

DRAFT = {"operation": "draft_create", "draft": {"kind": "plan", "title": "Synthetic draft", "content": "Synthetic text"},
         "idempotency_key": "synthetic-draft"}


async def execute_call(ndt, action, call_id="stable-call", **kwargs):
    execution = WorkerExecutionContext(parent_tool_call_id=call_id)
    return await ndt.execute(action, runtime=execution.bind(kwargs.pop("runtime", None)), **kwargs)


async def seed(ndt, *, call_id, state, operation="draft_create", references=None, arguments=None):
    await ndt.bind()
    refs = dict(references or {})
    if arguments is not None:
        refs["action_arguments_sha256"] = digest(ActionInput(action=arguments).action.model_dump(mode="json"))
    async with ndt.sf() as session:
        row = NdtActionRow(action_id=digest([call_id, "ndt_action"]), owner_user_id=ndt.owner,
            project_id=ndt.project_id, thread_id=ndt.thread_id, operation=operation,
            tool_version="ndt-tools-v3", state=state, references=refs)
        session.add(row)
        await session.commit()
        return row.action_id


async def audit(ndt, action_id):
    async with ndt.sf() as session:
        row = await session.get(NdtActionRow, action_id)
        return {"state": row.state, "error_code": row.error_code, "references": dict(row.references), "elapsed_ms": row.elapsed_ms}


def test_recovery_preserves_terminal_and_waiting_records_and_is_idempotent(ndt):
    async def run():
        running = await seed(ndt, call_id="crashed-write", state="running", references={"deliverable_id": "known-reference"}, arguments=DRAFT)
        read = await seed(ndt, call_id="crashed-read", state="running", operation="project")
        preserved = []
        for state in ("succeeded", "failed", "blocked", "interrupted", "waiting_parameters", "waiting_approval"):
            action_id = await seed(ndt, call_id=state, state=state, references={"version": 7})
            preserved.append((action_id, await audit(ndt, action_id)))
        assert await recover_running_actions(ndt.sf) == 2
        for action_id in (running, read):
            saved = await audit(ndt, action_id)
            assert saved["state"] == "interrupted" and saved["error_code"] == "gateway_restarted"
            assert saved["references"]["effect_status"] == "unknown"
        assert (await audit(ndt, running))["references"]["deliverable_id"] == "known-reference"
        recovered = await audit(ndt, running)
        assert await recover_running_actions(ndt.sf) == 0
        assert await audit(ndt, running) == recovered
        for action_id, before in preserved:
            assert await audit(ndt, action_id) == before

    asyncio.run(run())


def test_actual_gateway_runtime_recovers_actions_and_plans_before_yield(ndt, gateway, monkeypatch):
    from fastapi import FastAPI

    import deerflow.runtime as runtime
    from app.gateway import deps
    from deerflow.persistence import engine
    from deerflow.runtime.checkpointer import async_provider
    from deerflow.runtime.events import store as event_store

    @asynccontextmanager
    async def resource(*args):
        yield SimpleNamespace()

    manager = SimpleNamespace(reconcile_orphaned_inflight_runs=AsyncMock(return_value=[]), shutdown=AsyncMock())
    monkeypatch.setattr(runtime, "make_stream_bridge", resource)
    monkeypatch.setattr(runtime, "make_store", resource)
    monkeypatch.setattr(async_provider, "make_checkpointer", resource)
    monkeypatch.setattr(engine, "init_engine_from_config", AsyncMock())
    monkeypatch.setattr(engine, "get_engine", lambda: gateway.engine)
    monkeypatch.setattr(engine, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(engine, "close_engine", AsyncMock())
    monkeypatch.setattr(deps, "RunManager", lambda **kwargs: manager)
    monkeypatch.setattr(event_store, "make_run_event_store", lambda config: None)

    async def run():
        action_id = await seed(ndt, call_id="startup-crash", state="running", arguments=DRAFT)
        plan = await ndt.plan_store.create([PlanNode(node_id="worker", worker="temporary", role="editor", task="synthetic")])
        config = SimpleNamespace(database=SimpleNamespace(backend="sqlite"), run_events=None)
        async with deps.langgraph_runtime(FastAPI(), config):
            assert (await audit(ndt, action_id))["state"] == "interrupted"
            assert (await ndt.plan_store.read(plan.plan_id)).status == "interrupted"
        assert manager.shutdown.await_count == 1

    asyncio.run(run())


@pytest.mark.parametrize("state,error", [("succeeded", None), ("failed", "tool_failed"), ("blocked", "stale_version"),
                                        ("waiting_parameters", None), ("interrupted", "gateway_restarted")])
def test_stable_call_never_rewrites_or_redispatches_terminal_audit(ndt, monkeypatch, state, error):
    async def run():
        action_id = await seed(ndt, call_id="terminal", state=state, references={"error_witness": "kept"}, arguments=DRAFT)
        async with ndt.sf() as session:
            row = await session.get(NdtActionRow, action_id)
            row.error_code = error
            await session.commit()
        before = await audit(ndt, action_id)
        handler = AsyncMock(side_effect=AssertionError("terminal effect must not run"))
        monkeypatch.setattr(ndt, "dispatch", handler)
        trace = DelegationTrace("replayed-worker")
        result = await execute_call(ndt, DRAFT, "terminal", runtime=SimpleNamespace(context={"ndt_delegation_trace": trace}))
        assert result["state"] == state and result["data"]["audit_only"] is True
        assert result["data"]["recovered_execution"] is True and handler.await_count == 0
        if error in {"tool_failed", "gateway_restarted"}:
            assert result["effect_status"] == "unknown" and trace.snapshot()[0]["output_refs"]["effect_status"] == "unknown"
        assert await audit(ndt, action_id) == before
        assert trace.snapshot()[0]["state"] == state

    asyncio.run(run())


def test_startup_unknown_effect_is_not_retried_after_fresh_tools_constructed(ndt, monkeypatch):
    async def run():
        action_id = await seed(ndt, call_id="crashed", state="running", arguments=DRAFT)
        assert await recover_running_actions(ndt.sf) == 1
        before = await audit(ndt, action_id)
        fresh = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id)
        handler = AsyncMock(side_effect=AssertionError("unknown effect retried"))
        monkeypatch.setattr(fresh, "dispatch", handler)
        result = await execute_call(fresh, DRAFT, "crashed")
        assert result["state"] == "interrupted" and result["effect_status"] == "unknown"
        assert result["error_code"] == "gateway_restarted"
        assert handler.await_count == 0 and await audit(ndt, action_id) == before

    asyncio.run(run())


def test_running_call_is_not_claimed_twice_and_late_finish_cannot_replace_recovery(ndt, monkeypatch):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def dispatch(action, refs, *, runtime=None):
            calls.append(action.operation)
            entered.set()
            await release.wait()
            refs["deliverable_id"] = "late-result"
            return {"synthetic": True}

        monkeypatch.setattr(ndt, "dispatch", dispatch)
        task = asyncio.create_task(execute_call(ndt, DRAFT))
        await asyncio.wait_for(entered.wait(), 3)
        duplicate = await execute_call(ndt, DRAFT)
        assert duplicate["state"] == "blocked" and duplicate["error_code"] == "action_in_progress"
        assert ndt._delegation_state.snapshot() == (1, True)
        assert await recover_running_actions(ndt.sf) == 1
        before = await audit(ndt, duplicate["action_id"])
        release.set()
        late = await asyncio.wait_for(task, 3)
        assert late["state"] == "interrupted" and late["effect_status"] == "unknown"
        assert late["data"]["references"].get("deliverable_id") is None
        assert await audit(ndt, duplicate["action_id"]) == before
        assert calls == ["draft_create"] and ndt._delegation_state.snapshot() == (2, False)

    asyncio.run(run())


def test_two_initial_database_claims_dispatch_one_stable_action(ndt, gateway, monkeypatch):
    async def run():
        await ndt.bind()
        ready, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        lookups = []
        effects = []

        class RacingSession(AsyncSession):
            async def get(self, entity, ident, **kwargs):
                row = await super().get(entity, ident, **kwargs)
                if entity is NdtActionRow and row is None and len(lookups) < 2:
                    lookups.append(ident)
                    if len(lookups) == 2:
                        ready.set()
                    await asyncio.wait_for(ready.wait(), 3)
                return row

        async def dispatch(action, refs, *, runtime=None):
            effects.append(action.operation)
            entered.set()
            await release.wait()
            return {"synthetic": True}

        monkeypatch.setattr(ndt, "dispatch", dispatch)
        ndt.sf = async_sessionmaker(gateway.engine, class_=RacingSession, expire_on_commit=False)
        tasks = [asyncio.create_task(execute_call(ndt, DRAFT, "claim-race")) for _ in range(2)]
        try:
            await asyncio.wait_for(entered.wait(), 3)
            done, pending = await asyncio.wait(tasks, timeout=3, return_when=asyncio.FIRST_COMPLETED)
            assert len(done) == 1 and next(iter(done)).result()["error_code"] == "action_in_progress"
        finally:
            release.set()
        results = await asyncio.gather(*tasks)
        assert len(lookups) == 2 and effects == ["draft_create"]
        assert sorted(result["state"] for result in results) == ["blocked", "succeeded"]

    asyncio.run(run())


def test_same_operation_different_arguments_cannot_replay_or_reconcile(ndt, monkeypatch):
    async def run():
        action_id = await seed(ndt, call_id="payload", state="succeeded", arguments=DRAFT)
        before = await audit(ndt, action_id)
        other = {**DRAFT, "idempotency_key": "different-intent"}
        result = await execute_call(ndt, other, "payload")
        assert result["state"] == "blocked" and result["error_code"] == "action_replay_conflict"
        assert await ndt.reconcile_approval_call(other, "payload") is None
        assert await ndt.reconcile_approval_call(DRAFT, "payload") is not None
        assert await audit(ndt, action_id) == before

    asyncio.run(run())


def test_waiting_approval_reenters_same_payload_without_clearing_other_terminal_states(ndt, monkeypatch):
    async def run():
        attempts = []

        async def dispatch(action, refs, *, runtime=None):
            attempts.append(action.operation)
            if len(attempts) == 1:
                raise GraphBubbleUp()
            return {"synthetic": True}

        monkeypatch.setattr(ndt, "dispatch", dispatch)
        with pytest.raises(GraphBubbleUp):
            await execute_call(ndt, DRAFT, "waiting")
        action_id = digest(["waiting", "ndt_action"])
        assert (await audit(ndt, action_id))["state"] == "waiting_approval"
        resumed = await execute_call(ndt, DRAFT, "waiting")
        assert resumed["state"] == "succeeded" and attempts == ["draft_create", "draft_create"]
        again = await execute_call(ndt, DRAFT, "waiting")
        assert again["data"]["audit_only"] is True and len(attempts) == 2

    asyncio.run(run())


def test_legacy_waiting_without_payload_identity_cannot_automatically_resume(ndt, monkeypatch):
    async def run():
        action_id = await seed(ndt, call_id="legacy-wait", state="waiting_approval")
        before = await audit(ndt, action_id)
        handler = AsyncMock(side_effect=AssertionError("unverified legacy request resumed"))
        monkeypatch.setattr(ndt, "dispatch", handler)
        result = await execute_call(ndt, DRAFT, "legacy-wait")
        assert result["error_code"] == "action_replay_unverified" and result["effect_status"] == "unknown"
        assert handler.await_count == 0 and await audit(ndt, action_id) == before

    asyncio.run(run())


@pytest.mark.parametrize("state", ["succeeded", "failed", "blocked", "interrupted"])
def test_legacy_mutation_terminal_without_payload_identity_is_audit_only_and_blocked(ndt, monkeypatch, state):
    async def run():
        action_id = await seed(ndt, call_id="legacy-terminal", state=state)
        before = await audit(ndt, action_id)
        trace = DelegationTrace("legacy-worker")
        result = await execute_call(ndt, DRAFT, "legacy-terminal", runtime=SimpleNamespace(context={"ndt_delegation_trace": trace}))
        assert result["state"] == "blocked" and result["error_code"] == "action_replay_unverified"
        assert result["data"]["recorded_state"] == state and result["effect_status"] == "unknown"
        assert await audit(ndt, action_id) == before
        assert trace.snapshot()[0]["state"] == "blocked"
        assert trace.snapshot()[0]["output_refs"]["effect_status"] == "unknown"

    asyncio.run(run())


def test_actual_wait_parameters_resume_keeps_resume_call_identity(ndt, gateway):
    dataset = upload(gateway).json()

    async def run():
        wait = await execute_call(ndt, {"operation": "wait_parameters", "dataset_id": dataset["dataset_id"], "expected_version": 1}, "wait-data")
        assert wait["state"] == "waiting_parameters"
        action = {"operation": "resume", "action_id": wait["action_id"]}
        first = await execute_call(ndt, action, "resume-data")
        assert first["state"] == "succeeded"
        saved = await audit(ndt, first["action_id"])
        second = await execute_call(ndt, action, "resume-data")
        assert second["state"] == "succeeded" and second["data"]["audit_only"] is True
        assert await audit(ndt, first["action_id"]) == saved
        assert await ndt.reconcile_approval_call(action, "resume-data") is not None

    asyncio.run(run())


def test_final_commit_failure_still_ends_mutation_and_invalidates_cache(ndt, gateway, monkeypatch):
    class FailedFinalSession(AsyncSession):
        async def commit(self):
            if final.is_set():
                raise OSError("synthetic final commit unavailable")
            return await super().commit()

    final = threading.Event()
    ndt.sf = async_sessionmaker(gateway.engine, class_=FailedFinalSession, expire_on_commit=False)

    async def dispatch(action, refs, *, runtime=None):
        final.set()
        return {"synthetic_write_done": True}

    monkeypatch.setattr(ndt, "dispatch", dispatch)
    with pytest.raises(OSError, match="synthetic final"):
        asyncio.run(execute_call(ndt, DRAFT, "commit-crash"))
    assert ndt._delegation_state.snapshot() == (2, False)
    ndt.sf = gateway.session_factory
    saved = asyncio.run(audit(ndt, digest(["commit-crash", "ndt_action"])))
    assert saved["state"] == "running"


@pytest.mark.parametrize("failure", [TimeoutError, OSError])
def test_failed_mutation_keeps_unknown_effect_in_durable_audit_and_receipt(ndt, monkeypatch, failure):
    async def dispatch(action, refs, *, runtime=None):
        raise failure("synthetic unresolved mutation")

    monkeypatch.setattr(ndt, "dispatch", dispatch)

    async def run():
        trace = DelegationTrace("unknown-worker")
        result = await execute_call(ndt, DRAFT, "failed-mutation", runtime=SimpleNamespace(context={"ndt_delegation_trace": trace}))
        assert result["state"] == "failed" and result["effect_status"] == "unknown"
        assert (await audit(ndt, result["action_id"]))["references"]["effect_status"] == "unknown"
        assert trace.snapshot()[0]["output_refs"]["effect_status"] == "unknown"

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["success", "unknown"])
def test_real_worker_loop_mutation_blocks_old_cache_and_invalidates_after_finish(ndt, monkeypatch, outcome):
    model = CaptureModel(responses=[AIMessage("before change"), AIMessage("during change"), AIMessage("after change")])
    delegate, _ = real_delegate(ndt, monkeypatch, model)
    entered, release = threading.Event(), threading.Event()
    threads = []

    async def dispatch(action, refs, *, runtime=None):
        threads.append(threading.get_ident())
        entered.set()
        assert await asyncio.to_thread(release.wait, 5)
        if outcome == "unknown":
            raise TimeoutError("synthetic unknown write outcome")
        return {"synthetic": True}

    monkeypatch.setattr(ndt, "dispatch", dispatch)

    async def run():
        before = await delegate("temporary", "Inspect current state", role="editor")
        context = contextvars.copy_context()
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(context.run, asyncio.run, execute_call(ndt, DRAFT, "threaded-write"))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                assert ndt._delegation_state.snapshot() == (1, True)
                during = await delegate("temporary", "Inspect current state", role="editor")
                assert during["delegation_receipt"]["delegation_id"] != before["delegation_receipt"]["delegation_id"]
            finally:
                release.set()
            result = await asyncio.to_thread(task.result, 5)
        assert result["state"] == ("succeeded" if outcome == "success" else "failed")
        assert ndt._delegation_state.snapshot() == (2, False)
        after = await delegate("temporary", "Inspect current state", role="editor")
        assert after["delegation_receipt"]["reused"] is False
        assert len(model.captured) == 3 and threads[0] != threading.get_ident()

    asyncio.run(run())


def test_cache_admission_rechecks_generation_when_mutation_starts_after_fingerprint(ndt, monkeypatch):
    from app.ndt import experts

    model = CaptureModel(responses=[AIMessage("cached"), AIMessage("fresh")])
    delegate, _ = real_delegate(ndt, monkeypatch, model)
    original = experts.delegation_fingerprint

    async def run():
        before = await delegate("temporary", "Read state", role="reader")

        def racing_fingerprint(**kwargs):
            # Deterministic mutation between snapshot and registry cache.get.
            ndt._delegation_state.begin_mutation()
            return original(**kwargs)

        monkeypatch.setattr(experts, "delegation_fingerprint", racing_fingerprint)
        try:
            after = await delegate("temporary", "Read state", role="reader")
        finally:
            ndt._delegation_state.finish_mutation()
        assert len(model.captured) == 2 and after["delegation_receipt"]["reused"] is False
        assert before["delegation_receipt"]["delegation_id"] != after["delegation_receipt"]["delegation_id"]

    asyncio.run(run())


def test_parallel_worker_threads_do_not_lose_generation_updates():
    state = DelegationState()
    barrier = threading.Barrier(4)

    def worker():
        barrier.wait(timeout=3)
        for _ in range(100):
            state.begin_mutation()
            state.finish_mutation()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: worker(), range(4)))
    assert state.snapshot() == (800, False)


def test_cache_lookup_and_mutation_admission_have_one_thread_lock():
    state = DelegationState()
    started = threading.Event()

    def write():
        started.set()
        state.begin_mutation()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with state.cache_guard(0) as cacheable:
            assert cacheable
            future = pool.submit(write)
            assert started.wait(3)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.05)
        future.result(timeout=3)
    assert state.snapshot() == (1, True)
    state.finish_mutation()


@pytest.mark.parametrize("parent", ["", "approval-call"])
def test_plan_node_call_identity_is_unique_without_parent_and_preserves_legacy_parent_digest(parent):
    ids = []
    node = PlanNode(node_id="same-node", worker="temporary", role="editor", task="synthetic", max_attempts=1)

    async def execute(action, attempt):
        ids.append(attempt.parent_tool_call_id)
        return {"state": "failed", "error_code": "not_started", "data": None}

    async def run():
        ctx = WorkerExecutionContext(parent_tool_call_id=parent)
        await execute_plan([node], execute, execution=ctx, plan_id="first-plan")
        await execute_plan([node], execute, execution=ctx, plan_id="second-plan")
        if parent:
            assert ids == [digest([parent, "same-node", 1])] * 2
        else:
            assert ids == [digest(["first-plan", "same-node", 1]), digest(["second-plan", "same-node", 1])]

    asyncio.run(run())


@pytest.mark.parametrize("state", ["interrupted", "failed", "blocked"])
def test_plan_does_not_retry_an_interrupted_mutation_with_approvals_disabled(state):
    calls = []
    node = PlanNode(node_id="write", worker="ndt-report-writer", task="save synthetic draft",
        acceptance="ndt_action_verified", required_operations=["draft_create"], max_attempts=3)

    async def execute(action, attempt):
        calls.append(action)
        return {"state": "succeeded", "data": {"delegation_receipt": {
            "execution_status": "completed", "verification": {"status": "action_incomplete"},
            "actions": [{"operation": "draft_create", "state": state, "output_refs": {"effect_status": "unknown"}}],
        }}}

    result = asyncio.run(execute_plan([node], execute))
    assert result["status"] == "blocked" and len(calls) == 1
    assert result["nodes"][0]["reason"] == "unknown_mutation_requires_recovery"


def test_agent_factory_shares_mutation_state_between_lead_and_delegation(ndt, monkeypatch):
    from test_lead_agent_model_resolution import _make_app_config, _make_model

    import deerflow.agents.runtime as runtime
    from app.ndt import agent
    from deerflow.config.agents_config import AgentConfig

    captured = []
    model = CaptureModel(responses=[AIMessage("offline")])

    def make_delegate(operations, **kwargs):
        captured.append(operations)
        return AsyncMock()

    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda owner: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *args, **kwargs: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(runtime, "create_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(agent, "make_delegate", make_delegate)
    monkeypatch.setattr(agent, "build_ndt_orchestrator", lambda **kwargs: kwargs)
    config = _make_app_config([_make_model("test", supports_thinking=False)])
    config.subagents.enabled = True
    config.memory.enabled = False
    graph = agent.make_ndt_agent({"context": {"project_id": ndt.project_id, "thread_id": ndt.thread_id}}, app_config=config)
    lead = next(item.operations for item in graph["middleware"] if isinstance(item, agent.NdtScopeMiddleware))
    assert captured[0]._delegation_state is lead._delegation_state
    captured[0]._delegation_state.begin_mutation()
    assert lead._delegation_state.snapshot() == (1, True)
    captured[0]._delegation_state.finish_mutation()
