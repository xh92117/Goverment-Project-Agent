"""Server task budgets survive real snapshots and bound concurrent execution."""

import asyncio
import copy
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_ndt_review_20260917 import CaptureModel

from app.ndt.approval_store import ApprovalStore
from app.ndt.migrations import ensure_schema
from app.ndt.models import NdtExecutionSnapshotRow
from app.ndt.research import ResearchMiddleware, ResearchRun
from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
from deerflow.config.app_config import get_app_config
from deerflow.config.subagents_config import ResearchBudgetConfig
from deerflow.runtime.user_context import require_current_user


def ledger(**limits):
    return ResearchRun(ResearchBudgetConfig(**limits), budget_policy_version=1)


def response(tokens=10):
    return ModelResponse(result=[AIMessage(content="Verified result", usage_metadata={
        "input_tokens": tokens - 2, "output_tokens": 2, "total_tokens": tokens})])


async def saved_in_memory():
    """Use only in pure admission tests; SQL tests below exercise the real store."""


@pytest_asyncio.fixture
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'execution-budget.db'}")
    await ensure_schema(engine)
    repository = ApprovalStore(async_sessionmaker(engine, expire_on_commit=False), owner=str(require_current_user().id),
                              thread_id="budget-thread", project_id="", run_id="budget-run")
    try:
        yield repository
    finally:
        await engine.dispose()


def bind_persistence(run, store):
    async def persist():
        # Storage round-trip only; task-policy compilation is covered by Gateway tests.
        await store.save(config={}, runtime={"task_policy": {"version": 1}, "research": run.export_state()})
    run.persist_budget = persist
    return persist


@pytest.mark.parametrize("value", [True, False, 0, -1, "160", 1.5])
def test_request_tool_limit_is_strict_and_independent(value):
    with pytest.raises(ValidationError):
        ResearchBudgetConfig(max_tool_calls=value)
    assert ResearchBudgetConfig(max_model_calls=4).max_tool_calls == 160
    assert ResearchBudgetConfig(max_model_calls=1000).max_tool_calls == 160


def test_concurrent_tool_admission_and_identity_do_not_overspend():
    run = ledger(max_tool_calls=7)
    with ThreadPoolExecutor(max_workers=12) as pool:
        allowed = list(pool.map(lambda index: run.reserve_tool_attempt(f"call-{index}", "read_file"), range(40)))
    assert sum(allowed) == 7
    first = next(iter(run.tool_attempts))
    assert run.reserve_tool_attempt(first, "read_file")
    assert len(run.tool_attempts) == 7
    with pytest.raises(ValueError, match="changed operation"):
        run.reserve_tool_attempt(first, "write_file")
    assert not run.reserve_tool_attempt("new", "read_file")
    assert run.stage_capacity(model_calls=4, tool_calls=3)["tool_calls"] == 0


def test_concurrent_work_calls_preserve_two_closing_calls_for_all_roles():
    run = ledger(max_model_calls=8)
    with ThreadPoolExecutor(max_workers=12) as pool:
        attempts = list(pool.map(lambda index: run.reserve_model_attempt(lead=bool(index % 2)), range(40)))
    assert sum(attempt is not None for attempt in attempts) == 6
    assert run.reserve_model_attempt(lead=True, purpose="final_delivery") is None
    run.begin_closing()
    assert run.reserve_model_attempt(lead=True) is None
    assert run.reserve_model_attempt(lead=False, purpose="final_review") is None
    assert run.reserve_model_attempt(lead=True, purpose="final_review")
    assert run.reserve_model_attempt(lead=True, purpose="final_review") is None
    assert run.reserve_model_attempt(lead=True, purpose="final_delivery")
    assert run.reserve_model_attempt(lead=True, purpose="final_delivery") is None
    assert run.model_calls == 8


def test_closing_does_not_require_a_review_and_cannot_return_to_work():
    run = ledger()
    run.begin_closing()
    assert run.reserve_model_attempt(lead=True, purpose="final_delivery")
    assert run.reserve_model_attempt(lead=True, purpose="final_review") is None
    assert run.reserve_model_attempt(lead=True, purpose="final_delivery")
    assert run.closing == {"started": True, "model_calls": 2, "review_calls": 0}
    assert not run.reserve_tool_attempt("late", "read_file")
    assert not run.reserve_recovery("goal", "late-retry")
    assert not run.can_continue_work()


def test_strict_token_admission_preserves_actual_tail_reservations():
    run = ledger(max_model_calls=20, max_reserved_tokens=200, model_call_token_reserve=50)
    with ThreadPoolExecutor(max_workers=12) as pool:
        attempts = list(pool.map(lambda _: run.reserve_model_attempt(lead=True), range(40)))
    assert sum(attempt is not None for attempt in attempts) == 2
    assert run.snapshot()["reserved_model_tokens"] == 100
    run.begin_closing()
    assert run.reserve_model_attempt(lead=True, purpose="final_review")
    assert run.reserve_model_attempt(lead=True, purpose="final_delivery")
    assert run.snapshot()["reserved_model_tokens"] == 200
    assert run.reserve_model_attempt(lead=True, purpose="final_delivery") is None


@pytest.mark.asyncio
async def test_new_budget_requires_persistence_and_does_not_reinvoke_an_admission():
    run = ledger()
    called = []
    async def provider():
        called.append(True)
        return response()
    admission = run.reserve_model_attempt(lead=False)
    with pytest.raises(RuntimeError, match="durable budget persistence"):
        await run.invoke_reserved(admission, provider)
    assert not called and run.unknown_usage_calls == 0 and run.model_calls == 1
    run.persist_budget = saved_in_memory
    with pytest.raises(RuntimeError, match="missing or has already"):
        await run.invoke_reserved(admission, provider)
    assert not called


@pytest.mark.asyncio
async def test_real_sqlite_roundtrip_preserves_content_budget_and_tightened_limits(store):
    run = ledger(max_model_calls=8, max_tool_calls=3, timeout_seconds=90)
    persist = bind_persistence(run, store)
    batch = run.begin(research_id=None, binding=(store.owner, store.thread_id, "", "reader"),
                      goals=["Original goal"], assignment="Original goal", limits={"web_search": 1})
    batch.task.evidence["source"] = {"content": "Saved source body."}
    batch.close()
    assert run.reserve_tool_attempt("read-1", "read_file")
    assert run.reserve_tool_attempt("read-2", "read_file")
    assert run.reserve_recovery("original-goal:reader", "retry-1", progress_ref="receipt-1")
    for _ in range(2):
        admission = run.reserve_model_attempt(lead=False)
        async def provider():
            saved = (await store.snapshot())["runtime"]["research"]
            assert saved["model_calls"] == run.model_calls
            assert len(saved["tool_attempts"]) == 2
            return response()
        await run.invoke_reserved(admission, provider)
    run.deadline = time.monotonic() + 40
    run.begin_closing()
    assert run.reserve_model_attempt(lead=True, purpose="final_review")
    await persist()
    async with store.sf() as session:
        raw = await session.scalar(select(NdtExecutionSnapshotRow).where(*store.scope(NdtExecutionSnapshotRow)))
        assert raw.runtime_json["research"]["version"] == 2
        assert raw.runtime_json["research"]["budget_policy_version"] == 1
    saved = (await store.snapshot())["runtime"]["research"]
    assert saved["version"] == 1 and saved["tasks"][batch.task.research_id]["evidence"]["source"]["content"] == "Saved source body."
    restored = ResearchRun.restore(ResearchBudgetConfig(max_model_calls=6, max_tool_calls=1, timeout_seconds=60),
                                   saved, budget_policy_version=1)
    assert restored.model_calls == 3 and restored.tokens == 20
    assert restored.tool_attempts == run.tool_attempts and restored.recovery_attempts == run.recovery_attempts
    assert restored.closing == run.closing
    assert restored.snapshot()["seconds_remaining"] <= 10
    assert restored.config.max_tool_calls == 1 and restored.config.max_model_calls == 6
    restored.resume_clock()
    assert not restored.reserve_tool_attempt("read-3", "read_file")
    widened = ResearchRun.restore(ResearchBudgetConfig(max_model_calls=200, max_tool_calls=500),
                                 restored.export_state(), budget_policy_version=1)
    assert widened.config.max_tool_calls == 1 and widened.config.max_model_calls == 6
    assert widened.tool_attempts == run.tool_attempts
    assert not widened.reserve_recovery("original-goal:reader", "new-worker-retry")


@pytest.mark.asyncio
async def test_sqlite_unknown_model_usage_never_releases_tail_or_unresolved_charge(store):
    run = ledger(max_reserved_tokens=300, model_call_token_reserve=50)
    persist = bind_persistence(run, store)
    admission = run.reserve_model_attempt(lead=True)
    async def provider():
        raise httpx.ReadError("Synthetic lost response")
    with pytest.raises(httpx.ReadError):
        await run.invoke_reserved(admission, provider)
    await persist()
    saved = (await store.snapshot())["runtime"]["research"]
    restored = ResearchRun.restore(run.config, saved, budget_policy_version=1)
    restored.resume_clock()
    restored.begin_closing()
    assert restored.unknown_usage_calls == 1 and restored.snapshot()["reserved_model_tokens"] == 50
    assert restored.reserve_model_attempt(lead=True, purpose="final_delivery") is None


@pytest.mark.parametrize("corruption", ["missing_policy", "no_expected_policy", "future", "missing_limits", "negative_calls", "false_tool_limit", "bad_closing", "duplicate_recovery"])
def test_new_ledger_never_silently_degrades_or_resets(corruption):
    run = ledger()
    assert run.reserve_recovery("goal", "attempt")
    saved = run.export_state()
    expected = 1
    if corruption == "missing_policy":
        saved.pop("budget_policy_version")
    elif corruption == "no_expected_policy":
        expected = None
    elif corruption == "future":
        saved["budget_policy_version"] = 2
    elif corruption == "missing_limits":
        saved.pop("budget_limits")
    elif corruption == "negative_calls":
        saved["model_calls"] = -1
    elif corruption == "false_tool_limit":
        saved["budget_limits"]["max_tool_calls"] = False
    elif corruption == "bad_closing":
        saved["closing"]["model_calls"] = 1
    else:
        saved["recovery_attempts"]["other-goal"] = copy.deepcopy(saved["recovery_attempts"]["goal"])
    with pytest.raises(ValueError):
        ResearchRun.restore(run.config, saved, budget_policy_version=expected)


def test_legacy_default_preserves_old_ledger_and_cannot_be_upgraded_on_restore():
    run = ResearchRun(ResearchBudgetConfig(max_model_calls=4, max_tool_calls=1))
    assert all(run.model_attempt(lead=True) for _ in range(4))
    assert run.reserve_tool_attempt("one", "read_file") and run.reserve_tool_attempt("two", "read_file")
    saved = run.export_state()
    assert "budget_policy_version" not in saved and "tool_attempts" not in saved
    assert ResearchRun.restore(run.config, saved).model_calls == 4
    with pytest.raises(ValueError):
        ResearchRun.restore(run.config, saved, budget_policy_version=1)


def test_recovery_scope_and_request_ceiling_survive_restart_and_new_progress():
    run = ledger()
    with ThreadPoolExecutor(max_workers=8) as pool:
        admitted = list(pool.map(lambda index: run.reserve_recovery("same-goal:read", f"retry-{index}"), range(20)))
    assert sum(admitted) == 1
    for index in range(3):
        assert run.reserve_recovery(f"other-goal-{index}", f"other-{index}")
    restored = ResearchRun.restore(run.config, run.export_state(), budget_policy_version=1)
    restored.resume_clock()
    assert not restored.reserve_recovery("same-goal:read", "new-phase", progress_ref="new-receipt")
    assert not restored.reserve_recovery("another-goal", "fifth")
    first = restored.recovery_attempts["same-goal:read"]["attempts"][0]
    assert restored.reserve_recovery("same-goal:read", first)
    with pytest.raises(ValueError, match="changed scope"):
        restored.reserve_recovery("changed-goal", first)
    assert restored.snapshot()["remaining_recovery_attempts"] == 0


@pytest.mark.asyncio
async def test_work_provider_timeout_leaves_original_closing_window():
    run = ledger(timeout_seconds=1)
    run.persist_budget = saved_in_memory
    tail = run.budget_limits["closing_seconds"]
    run.deadline = time.monotonic() + tail + 0.03
    original_deadline = run.deadline
    cancelled = asyncio.Event()
    async def provider():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    admission = run.reserve_model_attempt(lead=False)
    with pytest.raises(TimeoutError):
        await run.invoke_reserved(admission, provider)
    assert cancelled.is_set() and run.unknown_usage_calls == 1
    assert run.deadline == original_deadline and run.snapshot()["work_seconds_remaining"] == 0
    run.begin_closing()
    final = run.reserve_model_attempt(lead=True, purpose="final_delivery")
    assert final is not None
    assert (await run.invoke_reserved(final, lambda: asyncio.sleep(0, result=response()))).result[0].text == "Verified result"


@pytest.mark.asyncio
async def test_execution_window_rechecked_after_persistence_before_send():
    run = ledger(max_reserved_tokens=300, model_call_token_reserve=50)
    async def persist():
        run.deadline = time.monotonic() + run.budget_limits["closing_seconds"] - 1
    run.persist_budget = persist
    calls = []
    async def provider():
        calls.append(True)
        return response()
    admission = run.reserve_model_attempt(lead=True)
    with pytest.raises(RuntimeError, match="window closed"):
        await run.invoke_reserved(admission, provider)
    assert not calls and run.unknown_usage_calls == 0 and not run.model_reservations


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["summary", "work", "final_review", "final_delivery"])
@pytest.mark.parametrize("error", [PermissionError, asyncio.CancelledError])
async def test_model_send_guard_rejection_is_not_sent_even_after_sql_restart(store, path, error):
    run = ledger(max_model_calls=10, max_reserved_tokens=500, model_call_token_reserve=50)
    bind_persistence(run, store)
    sent = []

    async def guard():
        saved = (await store.snapshot())["runtime"]["research"]
        assert saved["model_calls"] == 1 and len(saved["model_reservations"]) == 1
        raise error("Current task is no longer authorized")

    async def provider(*args, **kwargs):
        sent.append(True)
        return response().result[0] if path == "summary" else response()

    run.before_model_send = guard
    with pytest.raises(error):
        if path == "summary":
            await run.call_summary_model(SimpleNamespace(ainvoke=provider), "history", config={}, lead=True)
        else:
            if path != "work":
                run.begin_closing()
            attempt = run.reserve_model_attempt(lead=True, purpose=path)
            await run.invoke_reserved(attempt, provider)
    assert not sent and run.model_calls == 1 and not run.model_reservations and run.unknown_usage_calls == 0
    saved = (await store.snapshot())["runtime"]["research"]
    restored = ResearchRun.restore(run.config, saved, budget_policy_version=1)
    assert restored.unknown_usage_calls == 0 and not restored.model_reservations and restored.model_calls == 1
    assert restored.before_model_send is None  # Server rebinds the hook; snapshots cannot supply authority.


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_model_guard_uses_fresh_identity_only_during_provider_call(fails):
    run = ledger()
    run.persist_budget = saved_in_memory
    original = require_current_user()
    fresh = SimpleNamespace(id=original.id, system_role="member", token_epoch=2)

    async def guard():
        assert require_current_user() is original
        return fresh

    async def provider():
        assert require_current_user() is fresh
        assert run.has_active_model_admission()
        if fails:
            raise OSError("Synthetic provider failure")
        return response()

    run.before_model_send = guard
    attempt = run.reserve_model_attempt(lead=True)
    if fails:
        with pytest.raises(OSError):
            await run.invoke_reserved(attempt, provider)
    else:
        await run.invoke_reserved(attempt, provider)
    assert require_current_user() is original and not run.has_active_model_admission()
    assert run.unknown_usage_calls == int(fails)


@pytest.mark.asyncio
async def test_model_guard_cannot_extend_execution_deadline_or_return_no_identity():
    for missing in (False, True):
        run = ledger(max_reserved_tokens=300, model_call_token_reserve=50)
        run.persist_budget = saved_in_memory
        sent = []

        async def guard():
            if missing:
                return None
            run.deadline = time.monotonic() - 1
            return require_current_user()

        async def provider():
            sent.append(True)
            return response()

        run.before_model_send = guard
        with pytest.raises(PermissionError if missing else RuntimeError):
            await run.invoke_reserved(run.reserve_model_attempt(lead=True), provider)
        assert not sent and not run.model_reservations and run.unknown_usage_calls == 0


@pytest.mark.asyncio
async def test_guard_cleanup_storage_failure_keeps_durable_uncertainty_and_never_sends(store):
    run = ledger(max_reserved_tokens=300, model_call_token_reserve=50)
    persist = bind_persistence(run, store)
    saved, sent = [], []

    async def write_once():
        if saved:
            raise OSError("Injected unavailable snapshot store")
        await persist()
        saved.append(True)

    async def guard():
        raise PermissionError("Revoked account")

    async def provider():
        sent.append(True)
        return response()

    run.persist_budget, run.before_model_send = write_once, guard
    with pytest.raises(PermissionError) as caught:
        await run.invoke_reserved(run.reserve_model_attempt(lead=True), provider)
    assert isinstance(caught.value.__cause__, OSError)
    assert not sent and run.unknown_usage_calls == 0 and not run.model_reservations
    snapshot = (await store.snapshot())["runtime"]["research"]
    restored = ResearchRun.restore(run.config, snapshot, budget_policy_version=1)
    assert restored.unknown_usage_calls == 1 and restored.model_reservations


@pytest.mark.asyncio
async def test_provider_retries_share_request_limit_but_keep_original_goal_scope():
    run = ledger(max_model_calls=30)
    run.persist_budget = saved_in_memory
    retry = LLMErrorHandlingMiddleware(app_config=get_app_config(), propagate_errors=True, max_attempts=3)
    retry.retry_base_delay_ms = 0
    actual = []
    for goal in ["g1", "g2", "g3", "g4", "g5", "g1"]:
        middleware = ResearchMiddleware(run, recovery_scope=(goal,))
        request = SimpleNamespace(runtime=SimpleNamespace(context={}), model=SimpleNamespace(model_name="provider-a"))
        calls = []
        async def provider(_request):
            calls.append(True)
            if len(calls) == 1:
                raise httpx.ReadError("Synthetic transient response loss")
            return response()
        await retry.awrap_model_call(request, lambda value: middleware.awrap_model_call(value, provider))
        actual.append(len(calls))
    assert actual == [2, 2, 2, 2, 1, 1]
    assert run.model_calls == 10 and run.snapshot()["remaining_recovery_attempts"] == 0


@pytest.mark.asyncio
async def test_closing_middleware_uses_server_tool_scope_and_summary_cannot_spend_tail():
    run = ledger(max_model_calls=4)
    run.persist_budget = saved_in_memory
    for _ in range(2):
        attempt = run.reserve_model_attempt(lead=True)
        await run.invoke_reserved(attempt, lambda: asyncio.sleep(0, result=response()))
    with pytest.raises(RuntimeError, match="budget exhausted"):
        await run.call_summary_model(SimpleNamespace(), "history", config={}, lead=True)
    tools = [StructuredTool.from_function(lambda: "unused", name=name, description=name)
             for name in ("ndt_delivery", "ndt_action", "web_fetch")]
    middleware = ResearchMiddleware(run, lead=True)
    request = ModelRequest(model=CaptureModel(responses=[]), messages=[], tools=tools)
    seen = []
    async def provider(value):
        seen.append([tool.name for tool in value.tools])
        return response()
    await middleware.awrap_model_call(request, provider)
    await middleware.awrap_model_call(request, provider)
    await middleware.awrap_model_call(request, provider)
    assert seen == [["ndt_delivery"], ["ndt_delivery"]]
    assert run.model_calls == 4 and run.closing["review_calls"] == 0
    assert run.snapshot()["remaining_recovery_attempts"] == 3


def test_task_policy_cannot_extend_native_web_request_limit():
    run = ledger(max_searches=1)
    batch = run.begin(research_id=None, binding=("owner", "thread", "", "reader"), goals=["g"], assignment="g", limits={"web_search": 1})
    run.used["web_search"] = 1
    batch.close()
    assert run.max_extra(batch.task, "web_search") == 0
    run.tool_extensions["web_search"] = {"research_id": batch.task.research_id, "default_limit": 1, "extra_calls": 10}
    assert run.available(batch.task, "web_search") == 0
    with pytest.raises(ValueError, match="cannot restore"):
        ResearchRun.restore(run.config, run.export_state(), budget_policy_version=1)
