"""Offline fetch sharing regressions at the real scoped-tool boundary."""

import asyncio
import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from langchain_core.tools import StructuredTool

from app.ndt import integrations
from app.ndt.integrations import search_scoped_web_tools
from app.ndt.research import ResearchRun
from deerflow.config.subagents_config import ResearchBudgetConfig
from deerflow.tools.mcp_metadata import tag_mcp_tool

URL = "https://news.example.com/current"
BODY = "The public document defines the applicable scope and current conditions. " * 4
BINDING = ("owner", "thread", "project", "temporary", "public reader", ("web_fetch",), True)


def new_batch(run=None, binding=BINDING, persist_budget=None):
    run = run or ResearchRun(ResearchBudgetConfig(), persist_budget=persist_budget)
    return run.begin(research_id=None, binding=binding, goals=["Applicable scope"],
                     assignment=URL, limits={"web_fetch": 8})


def scoped(coroutine, batch, *, task=URL, mcp=False):
    tool = StructuredTool.from_function(coroutine=coroutine, name="web_fetch", description="Read public page")
    if mcp:
        tag_mcp_tool(tool)
    return search_scoped_web_tools([tool], task=task, research=batch)[0]


async def settled(tasks):
    async with asyncio.timeout(5):
        return await asyncio.gather(*tasks, return_exceptions=True)


async def wait_thread_event(event):
    assert await asyncio.to_thread(event.wait, 5)


async def wait_event(event):
    async with asyncio.timeout(5):
        await event.wait()


@pytest.fixture
def fetch_waits(monkeypatch):
    """Observe real waiter registration and cancellation without changing it."""
    entered = {count: threading.Event() for count in (1, 2, 3)}
    cancelled = {count: threading.Event() for count in (1, 2, 3)}
    counts, lock = [0, 0], threading.Lock()
    original = integrations._wait_for_fetch

    def record(index, events):
        with lock:
            counts[index] += 1
            for count, event in events.items():
                if counts[index] >= count:
                    event.set()

    async def observed(future, on_cancel=lambda: None):
        record(0, entered)

        def cancel():
            on_cancel()
            record(1, cancelled)

        return await original(future, cancel)

    monkeypatch.setattr(integrations, "_wait_for_fetch", observed)
    return SimpleNamespace(entered=entered, cancelled=cancelled)


def test_parallel_fetches_charge_once_keep_source_identity_and_audit_each_call(fetch_waits):
    async def check():
        current = new_batch()
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def fetch(url: str, max_chars: int | None = None):
            calls.append((url, max_chars))
            entered.set()
            await release.wait()
            return {"status": "ok", "content": BODY}

        tool = scoped(fetch, current)
        pending = [asyncio.create_task(tool.ainvoke({"url": URL})) for _ in range(3)]
        await wait_event(entered)
        await wait_thread_event(fetch_waits.entered[3])
        assert current.inflight == 1
        assert len(calls) == 1 and current.run.used["web_fetch"] == 1
        release.set()
        results = [json.loads(item) for item in await settled(pending)]
        source = next(iter(current.task.evidence.values()))
        assert len(current.task.evidence) == 1
        assert {item["evidence_id"] for item in results} == {source["evidence_id"]}
        assert source["content_hash"] == hashlib.sha256(BODY.encode()).hexdigest()
        assert len(current.audit["fetches"]) == 3
        assert sum(bool(entry.get("coalesced_in_research")) for entry in current.audit["fetches"]) == 2
        assert current.remaining["web_fetch"] == 7 and current.inflight == 0
        cached = json.loads(await tool.ainvoke({"url": URL, "max_chars": None}))
        assert cached["cached_in_research"]
        assert cached["content_hash"] == source["content_hash"]
        assert cached["fetched_at"] == source["fetched_at"]
        assert len(calls) == 1
        current.close()

    asyncio.run(check())


def test_different_reader_parameters_use_distinct_supplier_requests():
    async def check():
        current = new_batch()
        release, all_entered = asyncio.Event(), asyncio.Event()
        calls = []

        async def fetch(url: str, max_chars: int):
            calls.append(max_chars)
            if len(calls) == 2:
                all_entered.set()
            await release.wait()
            return {"status": "ok", "content": f"Reader option {max_chars}. {BODY}"}

        tool = scoped(fetch, current)
        pending = [asyncio.create_task(tool.ainvoke({"url": URL, "max_chars": size})) for size in (100, 200)]
        await wait_event(all_entered)
        assert sorted(calls) == [100, 200]
        release.set()
        assert all(isinstance(item, str) for item in await settled(pending))
        assert current.run.used["web_fetch"] == 2 and len(current.task.evidence) == 2
        current.close()

    asyncio.run(check())


@pytest.mark.parametrize("changed_scope", [None, 0, 4], ids=["different_research_id", "different_owner", "different_role"])
def test_separate_scoped_batches_do_not_share_requests(changed_scope):
    async def check():
        run = ResearchRun(ResearchBudgetConfig())
        binding = list(BINDING)
        if changed_scope is not None:
            binding[changed_scope] += "-other"
        batches = [new_batch(run), new_batch(run, binding=tuple(binding))]
        release, all_entered = asyncio.Event(), asyncio.Event()
        calls = []

        async def fetch(url: str):
            calls.append(url)
            if len(calls) == 2:
                all_entered.set()
            await release.wait()
            return {"status": "ok", "content": BODY}

        pending = [asyncio.create_task(scoped(fetch, batch).ainvoke({"url": URL})) for batch in batches]
        await wait_event(all_entered)
        assert len(calls) == 2
        release.set()
        assert all(isinstance(item, str) for item in await settled(pending))
        assert run.used["web_fetch"] == 2
        assert all(len(batch.task.evidence) == len(batch.audit["fetches"]) == 1 for batch in batches)
        for batch in batches:
            batch.close()

    asyncio.run(check())


def test_unapproved_wrapper_cannot_join_an_authorized_fetch():
    async def check():
        run = ResearchRun(ResearchBudgetConfig())
        allowed, denied = new_batch(run), new_batch(run)
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def fetch(url: str):
            calls.append(url)
            entered.set()
            await release.wait()
            return {"status": "ok", "content": BODY}

        pending = asyncio.create_task(scoped(fetch, allowed).ainvoke({"url": URL}))
        await wait_event(entered)
        rejection = await scoped(fetch, denied, task="Read only current search results.").ainvoke({"url": URL})
        assert rejection.startswith("Fetch blocked:")
        assert denied.audit["fetches"][-1]["reason"] == "url_not_from_current_search"
        assert not denied.task.evidence and denied.remaining["web_fetch"] == 8
        release.set()
        await settled([pending])
        assert len(calls) == 1 and run.used["web_fetch"] == 1
        allowed.close()
        denied.close()

    asyncio.run(check())


@pytest.mark.asyncio
async def test_exact_url_hint_only_returns_an_already_approved_spelling():
    original = "https://NEWS.example.com/current?section=standards"
    calls = []

    async def fetch(url: str):
        calls.append(url)
        return {"status": "ok", "content": BODY}

    batch = new_batch()
    tool = scoped(fetch, batch, task=original)
    normalized_host = original.replace("NEWS", "news")
    mismatch = await tool.ainvoke({"url": normalized_host})
    assert mismatch.startswith("Fetch blocked:") and original in mismatch
    other_query = await tool.ainvoke({"url": normalized_host.replace("standards", "reports")})
    assert other_query.startswith("Fetch blocked:") and original not in other_query
    other_path = await tool.ainvoke({"url": normalized_host.replace("/current", "/archive")})
    assert other_path.startswith("Fetch blocked:") and original not in other_path
    assert not calls and batch.run.used["web_fetch"] == 0
    await tool.ainvoke({"url": original})
    assert calls == [original] and batch.run.used["web_fetch"] == 1


def test_refresh_calls_bypass_normal_flight_and_each_charge_budget():
    async def check():
        current = new_batch()
        release, all_entered = asyncio.Event(), asyncio.Event()
        calls = []

        async def fetch(url: str):
            calls.append(url)
            if len(calls) == 3:
                all_entered.set()
            await release.wait()
            return {"status": "ok", "content": BODY}

        tool = scoped(fetch, current)
        pending = [asyncio.create_task(tool.ainvoke({"url": URL, "refresh": refresh})) for refresh in (False, False, True, True)]
        await wait_event(all_entered)
        assert len(calls) == 3 and current.run.used["web_fetch"] == 3
        release.set()
        assert all(isinstance(item, str) for item in await settled(pending))
        assert len(current.audit["fetches"]) == 4 and current.inflight == 0
        current.close()

    asyncio.run(check())


def test_mcp_fetches_keep_independent_authorized_invocations():
    async def check():
        current = new_batch()
        release, all_entered = asyncio.Event(), asyncio.Event()
        calls = []

        async def fetch(url: str):
            calls.append(url)
            if len(calls) == 2:
                all_entered.set()
            await release.wait()
            return {"status": "ok", "content": BODY}

        tool = scoped(fetch, current, mcp=True)
        pending = [asyncio.create_task(tool.ainvoke({"url": URL})) for _ in range(2)]
        await wait_event(all_entered)
        assert len(calls) == 2 and current.run.used["web_fetch"] == 2
        release.set()
        await settled(pending)
        assert len(current.audit["fetches"]) == 2
        current.close()

    asyncio.run(check())


def test_shared_wrapper_can_join_across_event_loops(fetch_waits):
    current = new_batch()
    entered, release = threading.Event(), threading.Event()
    calls = []

    async def fetch(url: str):
        calls.append(url)
        entered.set()
        assert await asyncio.to_thread(release.wait, 5)
        return {"status": "ok", "content": BODY}

    tool = scoped(fetch, current)

    def invoke():
        async def call():
            return await tool.ainvoke({"url": URL})
        return asyncio.run(call())

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(invoke)
        try:
            assert entered.wait(5)
            second = pool.submit(invoke)
            assert fetch_waits.entered[2].wait(5)
            # The supplier remains blocked, so a successful second pending call
            # must join the flight instead of reusing a completed body.
            assert not first.done() and not second.done()
            assert len(calls) == 1 and current.inflight == 1
        finally:
            release.set()
        results = [json.loads(future.result(timeout=5)) for future in (first, second)]
    assert results[0]["evidence_id"] == results[1]["evidence_id"]
    assert len(current.audit["fetches"]) == 2 and current.run.used["web_fetch"] == 1
    assert sum(bool(entry.get("coalesced_in_research")) for entry in current.audit["fetches"]) == 1
    current.close()


def test_one_cancelled_waiter_does_not_cancel_other_waiters_or_supplier(fetch_waits):
    async def check():
        current = new_batch()
        entered, release, supplier_cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def fetch(url: str):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                supplier_cancelled.set()
                raise
            return {"status": "ok", "content": BODY}

        tool = scoped(fetch, current)
        first = asyncio.create_task(tool.ainvoke({"url": URL}))
        await wait_event(entered)
        second = asyncio.create_task(tool.ainvoke({"url": URL}))
        await wait_thread_event(fetch_waits.entered[2])
        first.cancel()
        await wait_thread_event(fetch_waits.cancelled[1])
        assert not first.done() and not second.done() and not supplier_cancelled.is_set()
        assert current.inflight == 1
        release.set()
        results = await settled([first, second])
        assert isinstance(results[0], asyncio.CancelledError)
        assert json.loads(results[1])["status"] == "ok"
        assert current.run.used["web_fetch"] == 1 and current.inflight == 0
        assert len(current.audit["fetches"]) == 2
        current.close()

    asyncio.run(check())


def test_all_cancelled_waiters_wait_for_native_supplier_cleanup(fetch_waits):
    async def check():
        current = new_batch()
        entered, cleanup_entered, cleanup_release, cleaned = (asyncio.Event() for _ in range(4))

        async def fetch(url: str):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_entered.set()
                await cleanup_release.wait()
                cleaned.set()

        tool = scoped(fetch, current)
        pending = [asyncio.create_task(tool.ainvoke({"url": URL})) for _ in range(2)]
        await wait_event(entered)
        await wait_thread_event(fetch_waits.entered[2])
        for item in pending:
            item.cancel()
        await wait_event(cleanup_entered)
        assert current.inflight == 1 and current.task.active
        assert all(not item.done() for item in pending) and not cleaned.is_set()
        cleanup_release.set()
        results = await settled(pending)
        assert all(isinstance(item, asyncio.CancelledError) for item in results)
        assert cleaned.is_set() and current.inflight == 0 and not current.task.evidence
        assert current.run.used["web_fetch"] == 1
        assert len(current.audit["fetches"]) == 2 and len(current.task.fetches) == 1
        assert current.task.fetches[0]["status"] == "cancelled"
        current.close()

    asyncio.run(check())


def test_all_cancelled_waiters_wait_for_sync_worker_and_preserve_its_result(fetch_waits):
    entered, release, cleaned = threading.Event(), threading.Event(), threading.Event()
    current = new_batch()

    def fetch(url: str):
        entered.set()
        assert release.wait(5)
        cleaned.set()
        return {"status": "ok", "content": BODY}

    native = StructuredTool.from_function(fetch, name="web_fetch", description="Read public page")
    tool = search_scoped_web_tools([native], task=URL, research=current)[0]

    async def check():
        pending = [asyncio.create_task(tool.ainvoke({"url": URL})) for _ in range(2)]
        try:
            await wait_thread_event(entered)
            await wait_thread_event(fetch_waits.entered[2])
            for item in pending:
                item.cancel()
            await wait_thread_event(fetch_waits.cancelled[2])
            assert current.inflight == 1 and all(not item.done() for item in pending)
            assert not cleaned.is_set()
        finally:
            release.set()
        results = await settled(pending)
        assert all(isinstance(item, asyncio.CancelledError) for item in results)
        assert cleaned.is_set() and current.inflight == 0
        assert len(current.task.evidence) == 1 and current.run.used["web_fetch"] == 1
        assert len(current.audit["fetches"]) == 2 and len(current.task.fetches) == 1
        assert current.task.fetches[0]["status"] == "ok"

    asyncio.run(check())
    current.close()


def test_new_call_waits_for_cancelled_flight_cleanup_before_retrying(fetch_waits):
    async def check():
        current = new_batch()
        entered, cleanup_entered, cleanup_release = (asyncio.Event() for _ in range(3))
        calls, active = [], []

        async def fetch(url: str):
            calls.append(url)
            active.append(url)
            if len(calls) == 1:
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleanup_entered.set()
                    await cleanup_release.wait()
                    active.remove(url)
            else:
                assert len(active) == 1
                active.remove(url)
                return {"status": "ok", "content": BODY}

        tool = scoped(fetch, current)
        first = asyncio.create_task(tool.ainvoke({"url": URL}))
        await wait_event(entered)
        first.cancel()
        await wait_event(cleanup_entered)
        second = asyncio.create_task(tool.ainvoke({"url": URL}))
        await wait_thread_event(fetch_waits.entered[2])
        assert len(calls) == 1 and not second.done()
        cleanup_release.set()
        results = await settled([first, second])
        assert isinstance(results[0], asyncio.CancelledError)
        assert json.loads(results[1])["status"] == "ok"
        assert len(calls) == 2 and not active and current.run.used["web_fetch"] == 2
        current.close()

    asyncio.run(check())


@pytest.mark.parametrize("failure_stage", ["persist", "supplier"])
def test_shared_failure_resolves_waiters_and_later_call_can_retry(failure_stage, fetch_waits):
    async def check():
        started, release = asyncio.Event(), asyncio.Event()
        attempts, calls = [], []

        async def persist():
            attempts.append("persist")
            if failure_stage == "persist" and len(attempts) == 1:
                started.set()
                await release.wait()
                raise OSError("offline budget save failed")

        current = new_batch(persist_budget=persist)

        async def fetch(url: str):
            calls.append(url)
            if failure_stage == "supplier" and len(calls) == 1:
                started.set()
                await release.wait()
                raise OSError("offline supplier failure")
            return {"status": "ok", "content": BODY}

        tool = scoped(fetch, current)
        pending = [asyncio.create_task(tool.ainvoke({"url": URL})) for _ in range(2)]
        await wait_event(started)
        await wait_thread_event(fetch_waits.entered[2])
        release.set()
        errors = await settled(pending)
        assert all(isinstance(item, OSError) for item in errors)
        assert len(calls) == (0 if failure_stage == "persist" else 1)
        assert current.inflight == 0 and not current.task.evidence
        assert current.run.used["web_fetch"] == 1
        assert len(current.audit["fetches"]) == 2 and len(current.task.fetches) == 1
        retry = json.loads(await tool.ainvoke({"url": URL}))
        assert retry["status"] == "ok" and current.run.used["web_fetch"] == 2
        assert len(calls) == (1 if failure_stage == "persist" else 2)
        current.close()

    asyncio.run(check())


def test_failure_cache_is_audited_and_successful_refresh_supersedes_it():
    async def check():
        current = new_batch()
        calls = []

        async def fetch(url: str, max_chars: int | None = None):
            calls.append((url, max_chars))
            if len(calls) == 1:
                return "Error: Request to Jina API failed: ConnectTimeout:"
            return {"status": "ok", "content": BODY}

        tool = scoped(fetch, current)
        first = json.loads(await tool.ainvoke({"url": URL}))
        original_failure_time = current.task.fetches[-1]["failed_at"]
        cached_failure = json.loads(await tool.ainvoke({"url": URL}))
        assert first["code"] == "reader_connection_failed" and cached_failure["cached_failure"]
        assert len(current.audit["fetches"]) == 2 and len(current.task.fetches) == 1
        assert current.task.fetches[-1]["failed_at"] == original_failure_time
        assert current.audit["fetches"][-1]["failed_at"] == original_failure_time
        refreshed = json.loads(await tool.ainvoke({"url": URL, "refresh": True}))
        cached_success = json.loads(await tool.ainvoke({"url": URL}))
        assert refreshed["status"] == cached_success["status"] == "ok"
        assert cached_success["cached_in_research"] and not cached_success.get("cached_failure")
        assert len(calls) == current.run.used["web_fetch"] == 2
        assert len(current.task.evidence) == 1
        current.close()

    asyncio.run(check())


def test_checkpoint_cannot_finish_while_source_registration_is_pending(monkeypatch):
    current = new_batch()
    entered, release = threading.Event(), threading.Event()
    original_source = current.source

    def gated_source(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original_source(*args, **kwargs)

    monkeypatch.setattr(current, "source", gated_source)

    async def fetch(url: str):
        return {"status": "ok", "content": BODY}

    tool = scoped(fetch, current)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(lambda: asyncio.run(tool.ainvoke({"url": URL})))
        try:
            assert entered.wait(5)
            assert current.inflight == 1
            result = asyncio.run(current.progress_tool().ainvoke({"outcome": "needs_more", "summary": "Wait for the source.",
                                                                  "gaps": ["Applicable scope"], "next_strategy": "Inspect the pending source."}))
            assert result["status"] == "rejected" and current.report is None
        finally:
            release.set()
        assert json.loads(pending.result(timeout=5))["status"] == "ok"
    assert current.inflight == 0 and len(current.task.evidence) == 1
    current.close()
