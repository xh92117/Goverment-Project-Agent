"""Offline checks for cancellation of scoped blocking web providers."""

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest
from langchain_core.tools import BaseTool, StructuredTool, Tool
from pydantic import BaseModel

from app.ndt.integrations import search_scoped_web_tools
from app.ndt.research import ResearchRun
from deerflow.config.subagents_config import ResearchBudgetConfig

URL = "https://example.com/public-record"


class SearchArgs(BaseModel):
    query: str


class FetchArgs(BaseModel):
    url: str


@pytest.mark.parametrize("tool_name,kind", [
    (name, kind) for name in ("web_search", "web_fetch")
    for kind in ("structured", "simple", "base")
] + [("web_search", "ddgs")])
@pytest.mark.parametrize("failed", [False, True])
def test_sync_web_cancellation_waits_and_records_actual_result(monkeypatch, tool_name, kind, failed):
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def blocking(value):
        calls.append(value)
        entered.set()
        assert release.wait(5)
        finished.set()
        if failed:
            raise RuntimeError("provider failed after cancellation")
        return (json.dumps({"results": [{"url": URL}]}) if tool_name == "web_search"
                else "Public current record: the service is available.")

    def search(query: str):
        return blocking(query)

    def fetch(url: str):
        return blocking(url)

    function = search if tool_name == "web_search" else fetch
    schema = SearchArgs if tool_name == "web_search" else FetchArgs
    if kind == "structured":
        original = StructuredTool.from_function(function, name=tool_name, description="Read")
    elif kind == "simple":
        original = Tool(name=tool_name, description="Read", func=function, args_schema=schema)
    elif kind == "base":
        class BlockingTool(BaseTool):
            name: str = tool_name
            description: str = "Read"
            args_schema: type[BaseModel] = schema

            def _run(self, **kwargs):
                return function(**kwargs)

        original = BlockingTool()
    else:
        from deerflow.community.ddg_search import tools as ddg

        def ddg_search(**kwargs):
            rows = json.loads(blocking(kwargs["query"]))["results"]
            return [{"href": row["url"]} for row in rows]

        monkeypatch.setattr(ddg, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
        monkeypatch.setattr(ddg, "_search_text", ddg_search)
        original = ddg.web_search_tool

    run = ResearchRun(ResearchBudgetConfig())
    current = run.begin(research_id=None, binding=("test",), goals=["Current status"], assignment="Read", limits={tool_name: 1})
    wrapped = search_scoped_web_tools([original], task=URL, research=current)[0]
    args = {"query": "public status"} if tool_name == "web_search" else {"url": URL}

    async def check():
        pending = asyncio.create_task(wrapped.ainvoke(args))
        try:
            async with asyncio.timeout(5):
                while not entered.is_set():
                    await asyncio.sleep(0.005)
            for _ in range(2):
                pending.cancel()
                await asyncio.sleep(0.01)
                assert not pending.done()
                assert current.inflight == 1
                assert not finished.is_set()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert finished.is_set()
            assert current.inflight == 0
            assert run.used[tool_name] == 1
            assert len(calls) == 1
            audit = current.task.searches if tool_name == "web_search" else current.task.fetches
            assert len(audit) == 1
            assert audit[0]["status"] == ("error" if failed and kind == "ddgs" else "failed" if failed else "completed")
            if failed:
                assert audit[0].get("error_type") == "RuntimeError" or audit[0].get("reported_error")
                assert not current.task.evidence
            elif tool_name == "web_search":
                assert URL in current.task.approved_urls
                assert audit[0]["result_count"] == 1
            else:
                assert len(current.task.evidence) == 1
                assert next(iter(current.task.evidence.values()))["content"].startswith("Public current record")
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            current.close()

    asyncio.run(check())


@pytest.mark.parametrize("tool_name", ["web_search", "web_fetch"])
def test_native_async_web_tool_keeps_cooperative_cancellation(tool_name):
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def search(query: str):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    async def fetch(url: str):
        return await search(url)

    original = StructuredTool.from_function(coroutine=search if tool_name == "web_search" else fetch,
                                           name=tool_name, description="Read")
    run = ResearchRun(ResearchBudgetConfig())
    current = run.begin(research_id=None, binding=("test",), goals=["Status"], assignment="Read", limits={tool_name: 1})
    wrapped = search_scoped_web_tools([original], task=URL, research=current)[0]

    async def check():
        pending = asyncio.create_task(wrapped.ainvoke({"query": "status"} if tool_name == "web_search" else {"url": URL}))
        try:
            async with asyncio.timeout(5):
                await entered.wait()
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert cleaned.is_set()
            assert current.inflight == 0
            assert run.used[tool_name] == 1
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            current.close()

    asyncio.run(check())
