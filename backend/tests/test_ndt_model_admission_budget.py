"""Offline admission, crash/recovery and summary calls share one request ledger."""

import asyncio
import copy
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError

from app.ndt.research import ResearchMiddleware, ResearchRun
from deerflow.agents.middlewares.summarization_middleware import AgentBaseSummarizationMiddleware
from deerflow.config.subagents_config import ResearchBudgetConfig


def budget(**overrides):
    return ResearchBudgetConfig(max_reserved_tokens=100, model_call_token_reserve=50, **overrides)


def response(total=20):
    return ModelResponse(result=[AIMessage(content="checked", usage_metadata={
        "input_tokens": total - 5, "output_tokens": 5, "total_tokens": total})])


def request():
    return SimpleNamespace(runtime=SimpleNamespace(context={}))


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["phase", "budget"])
async def test_report_cannot_start_a_page_after_work_stops(monkeypatch, gate):
    from unittest.mock import AsyncMock

    from langchain.agents.middleware.types import ModelRequest

    from app.ndt.report_review import review_report_handoff

    report = {"deliverable_id": "d", "version_id": "v", "content_hash": "hash",
              "title": "报告", "body": "待核验", "sources": []}
    monkeypatch.setattr("app.ndt.report_review.load_report_context",
                        AsyncMock(return_value={"context_hash": "snapshot", "reports": [report]}))
    run = ResearchRun(ResearchBudgetConfig(), budget_policy_version=1)
    if gate == "budget":
        run.begin_closing()
    approval = SimpleNamespace(control=SimpleNamespace(before_model_send=AsyncMock()),
                               can_additional_model_call=lambda: gate != "phase")
    handler = AsyncMock()
    result = await review_report_handoff(ModelRequest(model=None, messages=[]), handler, None, {"summary": "已保存"},
                                         research_run=run, approval_middleware=approval)
    review = result.result[-1].additional_kwargs["report_source_review"]
    assert review["reason"] == ("review_budget_exhausted" if gate == "budget" else "review_phase_blocked")
    assert review["status"] == "unreviewed" and "reports" not in review
    handler.assert_not_awaited()
    assert run.model_calls == 0 and not run.model_reservations


@pytest.mark.parametrize("strict", [False, True])
def test_transient_retry_reenters_shared_budget_and_preserves_unknown_usage(strict):
    import httpx
    from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
    from deerflow.config.app_config import get_app_config

    async def run_case():
        run = ResearchRun(budget() if strict else ResearchBudgetConfig())
        saved = []
        async def persist():
            saved.append(run.export_state())
        run.persist_budget = persist
        research = ResearchMiddleware(run)
        retry = LLMErrorHandlingMiddleware(app_config=get_app_config(), propagate_errors=True, max_attempts=2)
        retry.retry_base_delay_ms = 0
        calls = []
        async def provider(req):
            calls.append(1)
            assert saved[-1]["model_calls"] == len(calls)
            if len(calls) == 1:
                raise httpx.ReadError("synthetic transport interruption")
            return response()
        await retry.awrap_model_call(request(), lambda req: research.awrap_model_call(req, provider))
        assert len(calls) == (1 if strict else 2)
        assert run.snapshot()["unknown_usage_calls"] == 1
        assert run.snapshot()["model_calls"] == len(calls)
        restored = ResearchRun.restore(run.config, run.export_state(), persist_budget=persist)
        if strict:
            assert restored.reserve_model_attempt(lead=True) is None
            assert restored.snapshot()["reserved_model_tokens"] == 50
    asyncio.run(run_case())


def test_exhausted_model_retries_propagate_and_cancellation_is_not_retried():
    import httpx
    from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
    from deerflow.config.app_config import get_app_config

    async def run_case():
        for error, expected in ((httpx.ReadError("offline"), 2), (asyncio.CancelledError(), 1), (ValueError("bad request"), 1)):
            retry = LLMErrorHandlingMiddleware(app_config=get_app_config(), propagate_errors=True, max_attempts=2)
            retry.retry_base_delay_ms = 0
            calls = []
            async def provider(req):
                calls.append(1)
                raise error
            with pytest.raises(type(error)):
                await retry.awrap_model_call(request(), provider)
            assert len(calls) == expected
    asyncio.run(run_case())


@pytest.mark.parametrize("values", [
    {"max_reserved_tokens": 100}, {"model_call_token_reserve": 50},
    {"max_reserved_tokens": True, "model_call_token_reserve": 50},
    {"max_reserved_tokens": 100, "model_call_token_reserve": False},
    {"max_reserved_tokens": 0, "model_call_token_reserve": 50},
    {"max_reserved_tokens": 100, "model_call_token_reserve": -1},
    {"max_reserved_tokens": "100", "model_call_token_reserve": 50},
    {"max_reserved_tokens": 100, "model_call_token_reserve": 1.5},
])
def test_reservation_requires_explicit_paired_positive_integers(values):
    with pytest.raises(ValidationError):
        ResearchBudgetConfig(**values)


def test_cross_thread_reservation_is_atomic():
    run = ResearchRun(budget(max_model_calls=100))
    with ThreadPoolExecutor(max_workers=16) as pool:
        attempts = list(pool.map(lambda _: run.reserve_model_attempt(lead=False), range(80)))
    assert len([attempt for attempt in attempts if attempt is not None]) == 2
    assert run.snapshot()["reserved_model_tokens"] == 100
    assert run.snapshot()["model_calls"] == 2


def test_concurrent_provider_calls_are_reserved_and_saved_before_send():
    async def exercise():
        saved, started = [], []
        release = asyncio.Event()
        both_started = asyncio.Event()
        run = ResearchRun(budget())

        async def persist():
            saved.append(run.export_state())

        run.persist_budget = persist

        async def provider(_):
            assert saved and sum(saved[-1]["model_reservations"].values()) >= 50
            started.append(1)
            if len(started) == 2:
                both_started.set()
            await release.wait()
            return response()

        tasks = [asyncio.create_task(ResearchMiddleware(run).awrap_model_call(request(), provider)) for _ in range(8)]
        await asyncio.wait_for(both_started.wait(), 2)
        assert len(started) == 2
        assert run.snapshot()["reserved_model_tokens"] == 100
        release.set()
        results = await asyncio.gather(*tasks)
        assert sum(item.result[0].content == "checked" for item in results) == 2
        assert run.snapshot()["reported_tokens"] == 40
        assert run.snapshot()["reserved_model_tokens"] == 0
        assert run.reserve_model_attempt(lead=True)
        assert run.reserve_model_attempt(lead=True) is None

    asyncio.run(exercise())


@pytest.mark.parametrize("usage", [None, {}, {"total_tokens": 5},
    {"input_tokens": 0, "output_tokens": -1, "total_tokens": -1},
    {"input_tokens": 1, "output_tokens": 1, "total_tokens": True},
    {"input_tokens": 1, "output_tokens": 1, "total_tokens": "2"},
    {"input_tokens": 1, "output_tokens": 1, "total_tokens": 4},
    {"input_tokens": False, "output_tokens": 1, "total_tokens": 1},
])
def test_unknown_or_invalid_usage_keeps_reservation_and_blocks(usage):
    run = ResearchRun(budget())
    attempt = run.reserve_model_attempt(lead=False)
    run.record_usage(SimpleNamespace(result=[SimpleNamespace(usage_metadata=usage)]), attempt_id=attempt)
    assert run.snapshot()["unknown_usage_calls"] == 1
    assert run.snapshot()["reserved_model_tokens"] == 50
    assert run.reserve_model_attempt(lead=True) is None


@pytest.mark.parametrize("result", [[], None, "malformed"])
def test_empty_or_malformed_result_is_unknown(result):
    run = ResearchRun(budget())
    attempt = run.reserve_model_attempt(lead=False)
    run.record_usage(SimpleNamespace(result=result), attempt_id=attempt)
    assert run.snapshot()["reserved_model_tokens"] == 50
    assert run.snapshot()["unknown_usage_calls"] == 1
    assert run.reserve_model_attempt(lead=True) is None


def test_partial_known_usage_is_counted_without_releasing_unknown_reservation():
    run = ResearchRun(budget())
    attempt = run.reserve_model_attempt(lead=False)
    run.record_usage(SimpleNamespace(result=[response().result[0], AIMessage(content="missing usage")]), attempt_id=attempt)
    assert run.snapshot()["reported_tokens"] == 20
    assert run.snapshot()["reserved_model_tokens"] == 50
    assert run.snapshot()["unknown_usage_calls"] == 1
    assert run.reserve_model_attempt(lead=True) is None


def test_provider_usage_exceeding_reservation_is_visible_and_fuses():
    run = ResearchRun(budget())
    attempt = run.reserve_model_attempt(lead=False)
    run.record_usage(response(60), attempt_id=attempt)
    assert run.snapshot()["reported_tokens"] == 60
    assert run.snapshot()["reserved_model_tokens"] == 0
    assert run.snapshot()["reservation_overruns"] == 1
    assert run.reserve_model_attempt(lead=True) is None


def test_persistence_failure_never_calls_provider_or_invents_unknown_usage():
    async def exercise():
        run = ResearchRun(budget())

        async def persist():
            raise OSError("offline snapshot failure")

        run.persist_budget = persist

        async def provider(_):
            pytest.fail("provider must not start")

        with pytest.raises(OSError):
            await ResearchMiddleware(run).awrap_model_call(request(), provider)
        assert run.snapshot()["model_calls"] == 1
        assert run.snapshot()["reserved_model_tokens"] == 0
        assert run.snapshot()["unknown_usage_calls"] == 0

    asyncio.run(exercise())


def test_strict_budget_without_durable_controller_never_calls_provider():
    async def exercise():
        run = ResearchRun(budget())

        async def provider(_):
            pytest.fail("provider must not start without durable persistence")

        with pytest.raises(RuntimeError, match="durable budget persistence"):
            await ResearchMiddleware(run).awrap_model_call(request(), provider)
        assert run.snapshot()["reserved_model_tokens"] == 0
        assert run.snapshot()["unknown_usage_calls"] == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("cancel", [False, True])
def test_provider_error_or_cancellation_keeps_inflight_reservation(cancel):
    async def exercise():
        run = ResearchRun(budget())
        started = asyncio.Event()

        async def persist():
            pass

        run.persist_budget = persist

        async def provider(_):
            started.set()
            if cancel:
                await asyncio.Event().wait()
            raise OSError("offline provider failure")

        task = asyncio.create_task(ResearchMiddleware(run).awrap_model_call(request(), provider))
        await started.wait()
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else OSError):
            await task
        assert run.snapshot()["reserved_model_tokens"] == 50
        assert run.snapshot()["unknown_usage_calls"] == 1
        assert run.reserve_model_attempt(lead=True) is None

    asyncio.run(exercise())


def test_restore_keeps_unresolved_reservation_and_stricter_configuration():
    run = ResearchRun(budget())
    attempt = run.reserve_model_attempt(lead=False)
    saved = run.export_state()
    restored = ResearchRun.restore(ResearchBudgetConfig(max_reserved_tokens=80, model_call_token_reserve=40), saved)
    assert restored.config.max_reserved_tokens == 80
    assert restored.config.model_call_token_reserve == 50
    assert restored.model_reservations == {attempt: 50}
    assert restored.reserve_model_attempt(lead=True) is None
    disabled = ResearchRun.restore(ResearchBudgetConfig(), saved)
    assert disabled.config.max_reserved_tokens == 100
    assert disabled.snapshot()["reserved_model_tokens"] == 50
    assert disabled.reserve_model_attempt(lead=True) is None


def test_settled_checkpoint_keeps_reported_usage_without_double_charge():
    run = ResearchRun(budget())
    attempt = run.reserve_model_attempt(lead=False)
    run.record_usage(response(), attempt_id=attempt)
    restored = ResearchRun.restore(run.config, run.export_state())
    assert restored.snapshot()["reported_tokens"] == 20
    assert restored.snapshot()["reserved_model_tokens"] == 0
    assert restored.snapshot()["unknown_usage_calls"] == 0
    assert restored.reserve_model_attempt(lead=True)


@pytest.mark.parametrize("old_schema", [False, True])
def test_enabling_strict_reservation_for_unattributed_legacy_calls_fails_closed(old_schema):
    legacy = ResearchRun(ResearchBudgetConfig())
    legacy.model_attempt(lead=True)
    saved = legacy.export_state()
    if old_schema:
        saved.pop("model_reservations")
        saved.pop("reservation_overruns")
    restored = ResearchRun.restore(budget(), saved)
    assert restored.reserve_model_attempt(lead=True) is None


def summary_model(run, saved):
    model = SimpleNamespace(_llm_type="offline-budget-test")
    model.with_config = lambda **_: model

    async def invoke(prompt, config):
        assert saved and run.snapshot()["reserved_model_tokens"] >= 50
        model.calls += 1
        return response().result[0]

    model.ainvoke, model.calls = invoke, 0
    model.invoke = lambda *_, **__: pytest.fail("synchronous provider must not start")
    return model


def test_summary_and_foreground_use_same_ledger_and_final_answer_call_reserve():
    async def exercise():
        saved = []
        run = ResearchRun(budget(max_model_calls=4))

        async def persist():
            saved.append(run.export_state())

        run.persist_budget = persist
        model = summary_model(run, saved)
        middleware = AgentBaseSummarizationMiddleware(model=model, trigger=("messages", 2), keep=("messages", 1),
            async_model_call=run.call_summary_model, summary_prompt="{messages}")
        assert await middleware._acreate_summary([HumanMessage(content="old constraints")]) == "checked"
        assert await middleware._acreate_summary([HumanMessage(content="next constraints")]) == "checked"
        with pytest.raises(RuntimeError, match="admission budget"):
            await middleware._acreate_summary([HumanMessage(content="third summary")])
        assert model.calls == 2
        assert run.snapshot()["model_calls"] == 2
        assert run.snapshot()["reported_tokens"] == 40
        # Non-lead summaries must not consume the two final lead-call slots.
        assert run.reserve_model_attempt(lead=True)

    asyncio.run(exercise())


def test_budgeted_sync_summary_fails_closed_without_replacing_history():
    run = ResearchRun(budget())
    model = summary_model(run, [])
    middleware = AgentBaseSummarizationMiddleware(model=model, trigger=("messages", 2), keep=("messages", 1),
        async_model_call=run.call_summary_model, summary_prompt="{messages}")
    messages = [HumanMessage(content="original history")]
    before = copy.deepcopy(messages)
    with pytest.raises(RuntimeError, match="requires async"):
        middleware._create_summary(messages)
    assert messages == before
    assert model.calls == 0
    assert run.snapshot()["model_calls"] == 0


def test_budgeted_sync_compaction_refuses_before_memory_hooks_and_keeps_messages():
    run = ResearchRun(budget())
    model = summary_model(run, [])
    hooks = []
    middleware = AgentBaseSummarizationMiddleware(model=model, trigger=("messages", 2), keep=("messages", 1),
        token_counter=len, async_model_call=run.call_summary_model, summary_prompt="{messages}",
        before_summarization=[lambda event: hooks.append(event)])
    messages = [HumanMessage(content="old user", id="old-user"), AIMessage(content="old answer", id="old-answer"),
        HumanMessage(content="current question", id="current-user")]
    before = copy.deepcopy(messages)
    with pytest.raises(RuntimeError, match="requires async"):
        middleware.before_model({"messages": messages}, SimpleNamespace(context={}))
    assert messages == before
    assert not hooks and model.calls == 0


def test_summary_callback_is_instance_local_for_independent_requests():
    async def exercise():
        runs = [ResearchRun(budget()) for _ in range(2)]
        models, middlewares = [], []
        for run in runs:
            saved = []

            async def persist(run=run, saved=saved):
                saved.append(run.export_state())

            run.persist_budget = persist
            model = summary_model(run, saved)
            models.append(model)
            middlewares.append(AgentBaseSummarizationMiddleware(model=model, trigger=("messages", 2), keep=("messages", 1),
                async_model_call=run.call_summary_model, summary_prompt="{messages}"))
        await asyncio.gather(*(middleware._acreate_summary([HumanMessage(content="old")]) for middleware in middlewares))
        assert [run.snapshot()["model_calls"] for run in runs] == [1, 1]
        assert [run.snapshot()["reported_tokens"] for run in runs] == [20, 20]
        assert [model.calls for model in models] == [1, 1]

    asyncio.run(exercise())


def test_real_agent_loop_accounts_summary_and_lead_once_before_each_send():
    from langchain.agents import create_agent
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel

    class OfflineModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    async def exercise():
        run = ResearchRun(budget())
        saved = []

        async def persist():
            saved.append(run.export_state())

        run.persist_budget = persist
        summary = AgentBaseSummarizationMiddleware(model=OfflineModel(responses=[response().result[0]]),
            trigger=("messages", 2), keep=("messages", 1), async_model_call=run.call_summary_model,
            summary_prompt="{messages}")
        graph = create_agent(model=OfflineModel(responses=[response().result[0]]),
            middleware=[summary, ResearchMiddleware(run, lead=True)])
        result = await graph.ainvoke({"messages": [HumanMessage(content="old constraint"),
            AIMessage(content="old answer"), HumanMessage(content="current request")]})
        assert result["messages"][-1].content == "checked"
        assert any(message.name == "summary" for message in result["messages"])
        assert run.snapshot()["model_calls"] == 2
        assert run.snapshot()["reported_tokens"] == 40
        assert len(saved) == 2
        assert [state["model_calls"] for state in saved] == [1, 2]
        assert all(sum(state["model_reservations"].values()) == 50 for state in saved)

    asyncio.run(exercise())


def test_summary_reservation_is_durable_before_send_and_recovery_preserves_it(tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.ndt.approval_store import ApprovalStore
    from app.ndt.approvals import ApprovalRuntime
    from app.ndt.migrations import ensure_schema

    async def exercise():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'summary-budget.db'}")
        try:
            await ensure_schema(engine)
            store = ApprovalStore(async_sessionmaker(engine, expire_on_commit=False),
                owner="synthetic-owner", thread_id="synthetic-thread", project_id="", run_id="synthetic-run")
            control = ApprovalRuntime(store, config={"context": {"thread_id": store.thread_id}}, app_config=SimpleNamespace())
            run = ResearchRun(budget(), persist_budget=control.persist)
            control.research = run
            await control.initialize()
            seen = []

            async def invoke(prompt, config):
                saved = (await store.snapshot())["runtime"]["research"]
                assert saved["model_calls"] == 1
                assert sum(saved["model_reservations"].values()) == 50
                seen.append(saved)
                # A crash before settlement cannot authorize another attempt.
                restored = ResearchRun.restore(run.config, saved)
                assert restored.snapshot()["reserved_model_tokens"] == 50
                assert restored.reserve_model_attempt(lead=True) is None
                return response().result[0]

            model = SimpleNamespace(ainvoke=invoke)
            assert (await run.call_summary_model(model, "synthetic history", config={})).content == "checked"
            assert len(seen) == 1
            await control.persist()
            settled = (await store.snapshot())["runtime"]["research"]
            restored = ResearchRun.restore(run.config, settled)
            assert restored.snapshot()["reported_tokens"] == 20
            assert restored.snapshot()["reserved_model_tokens"] == 0
            assert restored.reserve_model_attempt(lead=True)
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_default_mode_preserves_single_argument_usage_instrumentation():
    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        original, captured = run.record_usage, []

        def capture(returned):
            original(returned)
            captured.append(returned)

        run.record_usage = capture

        async def provider(_):
            return response()

        await ResearchMiddleware(run).awrap_model_call(request(), provider)

        async def summary(prompt, config):
            return response().result[0]

        await run.call_summary_model(SimpleNamespace(ainvoke=summary), "old constraints", config={})
        assert len(captured) == 2
        assert run.snapshot()["model_calls"] == 2
        assert run.snapshot()["reported_tokens"] == 40

    asyncio.run(exercise())
