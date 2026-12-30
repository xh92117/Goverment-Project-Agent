"""Explicit web tools and configured MCP servers for the NDT runtime."""

import asyncio
import json
import logging
import re
import threading
import time
from concurrent.futures import Future
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, StructuredTool, Tool
from pydantic import BaseModel, Field, create_model

from deerflow.tools.ndt_protocol import TOOL_OPERATIONS
from app.ndt.json_utils import canonical_json_hash
from app.ndt.research import canonical_url, reader_marked_truncated, source_withdrawn_response, split_reader_notes, webpage_prose
from app.ndt.standard_catalog_search import OFFICIAL_CATALOG_PROVIDER, official_catalog_query, official_catalog_search
from deerflow.community.ddg_search import tools as ddg_search
from deerflow.community.simple_web.tools import _valid_http_url
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp.cache import get_cached_mcp_tools
from deerflow.reflection import resolve_variable
from deerflow.runtime.user_context import get_current_user
from deerflow.tools.mcp_metadata import copy_mcp_identity, is_mcp_tool, tag_mcp_tool
from deerflow.tools.results import tool_result_outcome

WEB_TOOL_NAMES = {"web_search", "web_fetch"}
SANDBOX_TOOL_NAMES = {"bash", "ls", "glob", "grep", "read_file", "write_file", "str_replace"}
_ISOLATED_PROVIDERS = {
    "deerflow.community.aio_sandbox:AioSandboxProvider",
    "deerflow.community.aio_sandbox.aio_sandbox_provider:AioSandboxProvider",
}
logger = logging.getLogger(__name__)
_OFFICIAL_CATALOG_TOOL = StructuredTool.from_function(official_catalog_search, name=OFFICIAL_CATALOG_PROVIDER)


class WebLookupUnavailable(RuntimeError):
    """The server has no configured public web search/fetch capability."""


def research_tool_schema(tool):
    schema = tool.args_schema
    if tool.name != "web_fetch":
        return schema
    description = "Fetch again and charge the request budget to verify time-sensitive information."
    if isinstance(schema, type) and issubclass(schema, BaseModel):
        return create_model("FreshWebFetch", __base__=schema,
                            refresh=(bool, Field(default=False, description=description)))
    if isinstance(schema, dict):
        return {**schema, "properties": {**schema.get("properties", {}),
                "refresh": {"type": "boolean", "default": False, "description": description}}}
    return schema


def isolated_execution_enabled(app_config):
    # LocalSandboxProvider is a host filesystem adapter, not an isolation boundary.
    return app_config.sandbox.use in _ISOLATED_PROVIDERS


def temporary_tools(app_config, integrations=(), *, conversation_files=False):
    """Server-owned capability catalog; a generated role cannot expand it."""
    forbidden = {
        "ndt_action", *TOOL_OPERATIONS, "research_progress", "research_review", "research_extend", "report_source_review", "stage_progress", "ask_clarification", "task", "memory_search", "memory_get",
        "delegate", "delegate_temporary", "setup_agent", "update_agent", "skill_manage",
        "read_conversation_file", "write_conversation_file", "read_tool_output", "read_knowledge_handoff", *SANDBOX_TOOL_NAMES,
    }
    result = {tool.name: tool for tool in integrations if tool.name not in forbidden}
    if isolated_execution_enabled(app_config):
        from deerflow.sandbox import tools as sandbox_tools

        result.update({name: getattr(sandbox_tools, f"{name}_tool") for name in sorted(SANDBOX_TOOL_NAMES)})
    elif conversation_files:
        from app.ndt.conversation_files import read_conversation_file, write_conversation_file

        result.update({read_conversation_file.name: read_conversation_file, write_conversation_file.name: write_conversation_file})
    return result


def web_tools(app_config):
    tools = []
    for config in app_config.tools:
        if config.group == "web" and config.name in WEB_TOOL_NAMES:
            # Route previously shipped NDT tools to the current search adapters.
            # Explicit third-party providers keep their configuration.
            use = config.use
            if use in {
                f"deerflow.community.{provider}.tools:{config.name}_tool"
                for provider in ("simple_web", "agent_reach", "hybrid_search")
            }:
                provider = "ddg_search" if config.name == "web_search" else "jina_ai"
                use = f"deerflow.community.{provider}.tools:{config.name}_tool"
            tool = resolve_variable(use, BaseTool)
            if tool.name != config.name:
                raise ValueError(f"NDT web tool name mismatch: {config.name}")
            logger.info("NDT web tool name=%s configured=%s effective=%s", config.name, config.use, use)
            tools.append(tool)
    return tools


def _public_urls(text: str) -> set[str]:
    """Keep actual public URLs, including balanced parentheses in destinations."""
    urls = set()
    # Explicit URL boundaries preserve punctuation belonging to a document's path.
    pattern = (r'<(?P<angle>https?://[^\s<>]+)>'
               r'|(?P<quote>["\'\x60])(?P<quoted>https?://[^\s<>]+?)(?P=quote)'
               r'|\]\((?P<markdown>https?://(?:[^\s()<>]|\([^\s()<>]*\))+)\)'
               r'|(?P<bare>https?://[^\s<>"\'\x60，。；：！？、）】》」』“”‘’]+)')
    for match in re.finditer(pattern, text):
        url = match["angle"] or match["quoted"] or match["markdown"]
        if url is None:
            url = match["bare"].rstrip(".,;:!?]}")
            excess_closing = max(0, url.count(")") - url.count("("))
            trailing_closing = len(url) - len(url.rstrip(")"))
            if removable := min(excess_closing, trailing_closing):
                url = url[:-removable]
        if _valid_http_url(url):
            urls.add(url)
    return urls


def _approved_url_hint(url: str, approved_urls: set[str]) -> str:
    """Offer a known spelling for retry without authorizing the supplied URL."""
    def address(value):
        parts = urlparse(value)
        return parts._replace(netloc=parts.netloc.lower(), path=parts.path or "/")

    target = address(url)
    matches = [candidate for candidate in approved_urls.copy() if len(candidate) <= 2048 and address(candidate) == target]
    if len(matches) != 1:
        return ""
    return " Retry with this exact authorized URL: " + json.dumps(matches[0], ensure_ascii=False)


def _search_signature(tool, kwargs):
    """Bind empty results to the effective request, including provider defaults."""
    try:
        if tool is ddg_search.web_search_tool:
            query = kwargs["query"]
            arguments = {"query": query, **ddg_search.web_search_options(query, kwargs.get("max_results"))}
            provider = "ddgs"
        else:
            schema = tool.args_schema
            arguments = schema.model_validate(kwargs).model_dump(mode="json") if isinstance(schema, type) and issubclass(schema, BaseModel) else kwargs
            implementation = getattr(tool, "func", None) or getattr(tool, "coroutine", None) or type(tool)
            provider = (getattr(implementation, "__module__", type(implementation).__module__),
                        getattr(implementation, "__qualname__", type(implementation).__qualname__))
        return canonical_json_hash([provider, arguments])
    except (TypeError, ValueError):
        return None  # A provider-specific argument that cannot be compared safely.


async def _invoke_web_tool(tool, args):
    """Settle LangChain's sync worker before allowing its caller to cancel."""
    def normalize(result):
        if not is_mcp_tool(tool) or isinstance(result, ToolMessage) and result.status == "error":
            return result
        content = result.content if isinstance(result, ToolMessage) else result
        if isinstance(content, list):
            if not content or any(not isinstance(block, dict) or block.get("type") != "text"
                                  or not isinstance(block.get("text"), str) for block in content):
                raise ValueError("MCP web tools must return text content.")
            text = ToolMessage(content=content, tool_call_id="web_result").text
            return result.model_copy(update={"content": text}) if isinstance(result, ToolMessage) else text
        return result

    implementation = type(tool).ainvoke
    threaded = (
        implementation in (StructuredTool.ainvoke, Tool.ainvoke) and not tool.coroutine
        or implementation is BaseTool.ainvoke and type(tool)._arun is BaseTool._arun
    )
    if not threaded:
        try:
            return normalize(await tool.ainvoke(args)), False, None
        except Exception as exc:
            return None, False, exc
    pending = asyncio.create_task(tool.ainvoke(args))
    cancelled = False
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            if pending.cancelled():
                raise
            cancelled = True
        except Exception:
            break
    try:
        return normalize(pending.result()), cancelled, None
    except Exception as exc:
        return None, cancelled, exc


async def _wait_for_fetch(future, on_cancel=lambda: None):
    pending = asyncio.wrap_future(future)
    cancelled = False
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            if not cancelled:
                cancelled = True
                on_cancel()
    result, error = pending.result()
    return result, error, cancelled


def _coalesced_web_fetch(fetch, *, audit):
    """Share only in-flight reads within this worker's authorized tool wrapper."""
    flights = {}
    lock = threading.Lock()

    async def invoke(**kwargs):
        if kwargs.get("refresh"):
            return await fetch(**kwargs)
        try:
            key = json.dumps({name: value for name, value in kwargs.items() if name != "refresh"}, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            return await fetch(**kwargs)
        while True:
            with lock:
                flight = flights.get(key)
                closing = flight is not None and flight["closing"]
                joined = flight is not None
                if not closing:
                    if flight is None:
                        producer = asyncio.create_task(fetch(**kwargs))
                        flight = {"future": Future(), "producer": producer, "waiters": 0, "closing": False}
                        flights[key] = flight

                        def settled(task, current=flight):
                            try:
                                outcome = (task.result(), None)
                            except BaseException as exc:
                                outcome = (None, exc)
                            with lock:
                                if flights.get(key) is current:
                                    del flights[key]
                                current["future"].set_result(outcome)

                        producer.add_done_callback(settled)
                    flight["waiters"] += 1
            if not closing:
                break
            _, _, cancelled = await _wait_for_fetch(flight["future"])
            if cancelled:
                raise asyncio.CancelledError

        def cancel_waiter():
            with lock:
                flight["waiters"] -= 1
                if not flight["waiters"] and not flight["future"].done():
                    flight["closing"] = True
                    producer = flight["producer"]
                    producer.get_loop().call_soon_threadsafe(producer.cancel)

        result, error, cancelled = await _wait_for_fetch(flight["future"], cancel_waiter)
        if joined and audit is not None:
            entry = {"url": kwargs.get("url"), "status": "failed" if error else "completed", "coalesced_in_research": True}
            if error:
                entry["error_type"] = type(error).__name__
            else:
                content = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
                outcome = tool_result_outcome(ToolMessage(content=content, tool_call_id="coalesced_fetch"))
                entry["status"] = "completed" if outcome == "succeeded" else outcome
                try:
                    payload = result if isinstance(result, dict) else json.loads(result)
                    if isinstance(payload, dict):
                        entry["status"] = payload.get("status", entry["status"])
                except (TypeError, ValueError):
                    pass
            if cancelled:
                entry["cancelled"] = True
            audit["fetches"].append(entry)
        if cancelled:
            raise asyncio.CancelledError
        if error is not None:
            raise error
        return result

    return invoke


def search_scoped_web_tools(selected, *, task: str = "", preferred_engines=(), audit=None, research=None, checkpoint=None):
    """Allow task URLs, search results and links returned by readable fetched pages."""
    if research is not None and audit is None:
        audit = research.audit
    approved_urls = research.task.approved_urls if research else set()
    task_urls = _public_urls(task)
    approved_urls.update(task_urls)
    catalog_query = official_catalog_query(task) if research is not None and not task_urls and not preferred_engines else None
    tried_catalog = bool(catalog_query and any(row.get("provider") == OFFICIAL_CATALOG_PROVIDER for row in research.task.searches))
    scoped = []
    for original in selected:
        if original.name == "web_search":
            async def search(_tool=original, **kwargs):
                nonlocal tried_catalog
                query = kwargs.get("query")
                if not isinstance(query, str) or not query.strip() or len(query) > 200 or "\n" in query:
                    if audit is not None:
                        audit["searches"].append({"status": "rejected", "reason": "invalid_public_query"})
                    return json.dumps({"error": "Use a short public search query without project data.", "results": []})
                query = kwargs["query"] = query.strip()
                fields = getattr(_tool.args_schema, "model_fields", {})
                if preferred_engines and "engines" in fields and not kwargs.get("engines"):
                    kwargs["engines"] = ",".join(preferred_engines)
                sites = re.findall(r"\bsite:([\w.-]+)", query, re.I)
                use_catalog = (catalog_query and not tried_catalog and _tool is ddg_search.web_search_tool
                               and all(site.lower() in {"samr.gov.cn", "openstd.samr.gov.cn", "std.samr.gov.cn"} for site in sites))
                entry = {
                    "query": catalog_query if use_catalog else query,
                    "engines": OFFICIAL_CATALOG_PROVIDER if use_catalog else kwargs.get("engines") or kwargs.get("engine"),
                    "status": "started",
                    "result_count": 0,
                }
                if research:
                    if research.report or research.closed:
                        return json.dumps({"status": "blocked", "reason": "checkpoint_submitted", "results": []})
                    signature = canonical_json_hash([OFFICIAL_CATALOG_PROVIDER, catalog_query]) if use_catalog else _search_signature(_tool, kwargs)
                    if signature is not None:
                        entry["search_signature"] = signature
                    # A transport outage applies to the index, independently of keywords.
                    # Reuse only its failure status across this run's authorized workers.
                    now = time.time()
                    with research.run.lock:
                        cooling = any(row.get("engines") == entry["engines"] and 0 <= now - row["provider_failed_at"] < 60
                                      for peer in research.run.tasks.values() if peer.binding[:3] == research.task.binding[:3]
                                      for row in peer.searches if "provider_failed_at" in row)
                        previous = next((row for row in reversed(research.task.searches)
                                         if signature is not None and row.get("search_signature") == signature), {})
                    if previous.get("empty_result"):
                        audit["searches"].append({**entry, "status": "no_results", "cached_in_research": True})
                        return json.dumps({"status": "no_results", "reason_code": "no_results", "results": [],
                            "cached_in_research": True, "next_action": "The same query and search options already returned no results. Change a relevant search option, use another authorized source, or hand off the gap."})
                    if cooling:
                        audit["searches"].append({**entry, "status": "blocked", "reason": "provider_cooldown"})
                        return json.dumps({"status": "blocked", "code": "provider_cooldown", "results": [],
                            "next_action": "This index recently failed to connect. Read an authorized alternative URL from this task or hand off the gap. Changing keywords uses the same index."})
                    denied = research.take("web_search")
                    if denied:
                        return json.dumps({"status": "blocked", "reason": denied, "results": [], "next_action": "Submit research_progress with gaps and next_strategy; the orchestrator can renew this batch within the run budget."})
                if use_catalog:
                    tried_catalog = True
                    entry["provider"] = OFFICIAL_CATALOG_PROVIDER
                started = time.monotonic()
                cancelled = False
                try:
                    if research:
                        if checkpoint is not None:
                            checkpoint()
                        await research.run.persist_budget_reservation()
                    provider, arguments = (_OFFICIAL_CATALOG_TOOL, {"query": catalog_query}) if use_catalog else (_tool, kwargs)
                    result, cancelled, error = await _invoke_web_tool(provider, arguments)
                    if error is not None:
                        raise error
                except Exception as exc:
                    entry.update(status="failed", error_type=type(exc).__name__)
                    if isinstance(exc, (TimeoutError, ConnectionError, httpx.TransportError)):
                        entry["provider_failed_at"] = time.time()
                    if audit is not None:
                        audit["searches"].append(entry)
                    if research:
                        with research.run.lock:
                            research.task.searches.append(entry)
                    logger.warning("NDT web search failed engines=%s error=%s", entry["engines"], type(exc).__name__)
                    if cancelled:
                        raise asyncio.CancelledError from exc
                    raise
                finally:
                    entry["elapsed_ms"] = int((time.monotonic() - started) * 1000)
                    if research:
                        research.finish_call()
                try:
                    payload = result if isinstance(result, (dict, list)) else json.loads(result)
                    # Search providers expose either a bare list (Tavily/Exa)
                    # or an envelope (DDGS); both must authorize fetched sources.
                    if isinstance(payload, list):
                        payload = {"results": payload}
                    if not isinstance(payload, dict) or not isinstance(payload.get("results", []), list):
                        raise ValueError("Unrecognized search result")
                    failed = payload.get("error") or payload.get("status") in {"error", "failed", "rejected", "blocked"}
                    if "results" not in payload and not failed:
                        raise ValueError("Missing search results")
                    empty_result = not failed and not payload.get("results") and payload.get("status") in {
                        None, "no_results", "ok", "completed", "succeeded", "success"}
                    reported_results = payload.get("results", [])
                    results = [] if failed else [item for item in reported_results
                                                 if isinstance(item, dict) and isinstance(item.get("url"), str) and _valid_http_url(item["url"])]
                    if not failed and reported_results and not results:
                        failed = True
                        payload.update(status="failed", reason_code="provider_unusable_results",
                                       error="Search provider returned no usable public source links.")
                    payload["results"] = results
                    if "total_results" in payload:
                        payload["total_results"] = len(results)
                    approved_urls.update(item["url"] for item in results)
                    entry.update(
                        status=payload.get("status") or ("failed" if payload.get("error") else "completed"),
                        result_count=len(results),
                        reported_error=str(payload.get("error"))[:160] if payload.get("error") else None,
                        provider=payload.get("provider"),
                    )
                    if payload.get("reason_code"):
                        entry["reason_code"] = payload["reason_code"]
                    if research:
                        cooling_failure = (payload.get("reason_code") in {
                            "provider_timeout", "provider_connection_failed", "provider_rate_limited"}
                            if payload.get("reason_code") else payload.get("code") == "search_failed" and payload.get("error_type") in {
                                "TimeoutError", "TimeoutException", "ConnectError", "ConnectTimeout", "ReadTimeout", "ConnectionError", "RatelimitException"})
                        if failed and cooling_failure:
                            entry["provider_failed_at"] = time.time()
                        duplicates = 0
                        for item in results:
                            key = canonical_url(item["url"])
                            item["previously_seen"] = key in research.task.seen_urls
                            duplicates += int(item["previously_seen"])
                            research.task.seen_urls.add(key)
                        entry.update(duplicate_count=duplicates, new_url_count=len(results) - duplicates)
                        payload["research_feedback"] = {"duplicate_count": duplicates, "new_url_count": len(results) - duplicates,
                                                        "remaining_batch": dict(research.remaining), "note": "New URLs are candidates, not verified evidence. Check relevance; rewrite query or switch an available engine when unproductive."}
                        if use_catalog and results:
                            payload["research_feedback"]["note"] = (
                                "已按原任务的完整标准号查询官方目录。先读对应详情页，核实编号、版次和所问字段；"
                                "读到足够原文后直接提交 research_progress。")
                        if failed:
                            payload["research_feedback"]["note"] = (
                                "搜索入口执行失败。任务指定了备用来源时，下一步切换到该来源：已有获准链接就直接读取；"
                                "若只给出入口名称，在下一次 query 中原样写入其名称或标识及主题。仅改写主题关键词仍在使用同一入口。")
                    result = json.dumps(payload, ensure_ascii=False)
                    if empty_result:
                        entry["empty_result"] = True
                except (TypeError, ValueError, KeyError):
                    entry.update(status="failed", reported_error="invalid_search_response")
                    result = json.dumps({"status": "failed", "error": "Search provider returned an unrecognized response.", "results": []})
                if audit is not None:
                    audit["searches"].append(entry)
                if research:
                    with research.run.lock:
                        research.task.searches.append(dict(entry))
                logger.info("NDT web search status=%s engines=%s results=%s error=%s", entry["status"], entry["engines"], entry["result_count"], entry.get("reported_error"))
                if cancelled:
                    raise asyncio.CancelledError
                return result

            scoped.append(copy_mcp_identity(original, StructuredTool(
                name=original.name,
                description=original.description + " In this task, use a short public query of at most 200 characters; omit private project data.",
                args_schema=original.args_schema,
                coroutine=search,
                metadata=original.metadata,
            )))
        elif original.name == "web_fetch":
            async def fetch(_tool=original, **kwargs):
                refresh = kwargs.pop("refresh", False)
                reader_args = {key: value for key, value in kwargs.items() if key != "url"}
                url = kwargs.get("url")
                if not isinstance(url, str) or not _valid_http_url(url):
                    if audit is not None:
                        audit["fetches"].append({"status": "rejected", "reason": "invalid_public_url"})
                    return "Invalid URL: use a public HTTP(S) URL without credentials or sensitive query parameters."
                domain = urlparse(url).hostname
                if url not in approved_urls:
                    if audit is not None:
                        audit["fetches"].append({"domain": domain, "status": "blocked", "reason": "url_not_from_current_search"})
                    return ("Fetch blocked: use an exact public URL from this task, its search results, or a readable fetched page."
                            + _approved_url_hint(url, approved_urls))
                if research:
                    if research.report or research.closed:
                        return json.dumps({"status": "blocked", "reason": "checkpoint_submitted"})
                    if not refresh:
                        with research.run.lock:
                            previous = next((entry for entry in reversed(research.task.fetches)
                                             if entry.get("url") == url and entry.get("reader_args", {}) == reader_args), {})
                            source = research.task.cached_source(url, reader_args)
                            now = time.time()
                            code = previous.get("code")
                            failure_current = code == "reader_connection_failed" or (code == "source_withdrawn" and not source)
                            if failure_current and 0 <= now - previous.get("failed_at", 0) < 60:
                                audit["fetches"].append({**previous, "cached_failure": True})
                                return json.dumps({"status": "failed", "code": code, "url": url,
                                                   "error": previous.get("reported_error"), "cached_failure": True,
                                                   "next_action": "This URL already failed with the same reader options. Report the blocker or use an available alternative; refresh=true explicitly retries."})
                            ttl = research.run.config.fetch_cache_ttl_seconds
                            fetched_at = source.get("fetched_at") if source else None
                            if isinstance(fetched_at, (int, float)) and ttl > 0 and 0 <= now - fetched_at <= ttl:
                                if research.report or research.closed:
                                    return json.dumps({"status": "blocked", "reason": "checkpoint_submitted"})
                                audit["fetches"].append({"url": url, "domain": domain, "reader_args": reader_args, "status": "ok", "cached_in_research": True,
                                                         "truncated": source.get("truncated", False)})
                                return json.dumps({"status": "ok", **source, "cached_in_research": True}, ensure_ascii=False)
                    denied = research.take("web_fetch")
                    if denied:
                        return json.dumps({"status": "blocked", "reason": denied, "next_action": "Submit research_progress with current evidence, gaps and next_strategy."})
                    with research.run.lock:
                        withdrawal_at_start = research.task.withdrawals.get(canonical_url(url), 0)
                started = time.monotonic()
                cancelled = False
                try:
                    if research:
                        if checkpoint is not None:
                            checkpoint()
                        await research.run.persist_budget_reservation()
                    invocation = kwargs
                    if research and _tool.response_format == "content_and_artifact":
                        invocation = {"type": "tool_call", "name": _tool.name, "id": uuid4().hex, "args": kwargs}
                    result, cancelled, error = await _invoke_web_tool(_tool, invocation)
                    if isinstance(result, ToolMessage):
                        artifact = result.artifact
                        if result.status == "error":
                            result = {"status": "failed", "error": result.text}
                        elif isinstance(artifact, dict) and artifact.get("kind") == "web_page":
                            result = artifact
                        else:
                            result = result.content
                    if (isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 410
                            and canonical_url(str(error.request.url)) == canonical_url(url)):
                        result = {"status": "failed", "status_code": 410, "error": "Origin returned HTTP 410 Gone."}
                    elif error is not None:
                        raise error
                except asyncio.CancelledError:
                    entry = {"url": url, "domain": domain, "reader_args": reader_args, "status": "cancelled"}
                    if audit is not None:
                        audit["fetches"].append(entry)
                    if research:
                        research.task.fetches.append(dict(entry))
                    raise
                except Exception as exc:
                    if audit is not None:
                        entry = {"url": url, "domain": domain, "reader_args": reader_args, "status": "failed", "error_type": type(exc).__name__}
                        audit["fetches"].append(entry)
                        if research:
                            research.task.fetches.append(entry)
                    logger.warning("NDT web fetch failed domain=%s error=%s", domain, type(exc).__name__)
                    if cancelled:
                        raise asyncio.CancelledError from exc
                    raise
                else:
                    status = "completed"
                    content = ""
                    diagnostics = {}
                    try:
                        payload = result if isinstance(result, dict) else json.loads(result)
                        if isinstance(payload, dict):
                            status = payload.get("status") or ("failed" if payload.get("error") else "completed")
                            content = payload.get("content", "")
                            diagnostics = {key: payload[key] for key in ("error", "provider", "truncated", "code", "next_action") if key in payload}
                            if isinstance(payload.get("reader_notes"), list):
                                diagnostics["reader_notes"] = [note for note in payload["reader_notes"] if isinstance(note, str)]
                            if source_withdrawn_response(payload):
                                diagnostics["code"] = "source_withdrawn"
                    except (TypeError, ValueError):
                        if isinstance(result, str) and result.startswith(("Fetch request failed:", "Error:", "Invalid URL:")):
                            status = "failed"
                            diagnostics["error"] = result[:500]
                            if source_withdrawn_response(diagnostics):
                                diagnostics["code"] = "source_withdrawn"
                            elif any(marker in result for marker in ("ConnectTimeout", "ConnectError", "provider_cooldown")):
                                diagnostics.update(code="reader_connection_failed",
                                                   next_action="The reader connection failed. Check the reported fallback outcome; do not infer anti-bot protection "
                                                               "or retry the same URL. Report the failure or use an available alternative reader.")
                                if "Jina" in result:
                                    diagnostics["provider"] = "jina_ai"
                        elif isinstance(result, str):
                            content = result
                    if diagnostics.get("code") == "source_withdrawn":
                        status, content = "failed", ""
                        diagnostics.setdefault("error", "Origin returned HTTP 410 Gone.")
                        if research:
                            research.withdraw_source(url)
                    if isinstance(content, str):
                        notes = diagnostics.get("reader_notes")
                        if notes is None:
                            content, notes = split_reader_notes(content)
                            if notes:
                                diagnostics["reader_notes"] = notes
                        diagnostics["truncated"] = diagnostics.get("truncated") is True or len(content) > 60000 or reader_marked_truncated(notes)
                    readable = status in {"ok", "completed"} and isinstance(content, str) and _readable_web_content(content)
                    if research:
                        evidence_id = None
                        if readable:
                            evidence_id = research.source(url, content[:60000], truncated=diagnostics.get("truncated", False),
                                                          reader_args=reader_args, withdrawal_at_start=withdrawal_at_start,
                                                          reader_notes=diagnostics.get("reader_notes", []))
                            if evidence_id is None:
                                status, content = "failed", ""
                                diagnostics.update(code="source_withdrawn", error="The source was withdrawn during this read.")
                        elif status in {"ok", "completed"}:
                            status = "unreadable"
                        result = json.dumps({**diagnostics, "status": status, "url": url, "content": content[:60000] if isinstance(content, str) else "", "evidence_id": evidence_id,
                                             "duplicate_of": research.task.evidence[evidence_id].get("duplicate_of") if evidence_id else None}, ensure_ascii=False)
                    if readable and status in {"ok", "completed"}:
                        approved_urls.update(_public_urls(content[:60000]))
                    if audit is not None:
                        entry = {"url": url, "domain": domain, "reader_args": reader_args, "status": status, "truncated": diagnostics.get("truncated", False),
                                 "elapsed_ms": int((time.monotonic() - started) * 1000)}
                        if diagnostics.get("error"):
                            entry["reported_error"] = str(diagnostics["error"])[:500]
                        if diagnostics.get("code"):
                            entry["code"] = diagnostics["code"]
                        if diagnostics.get("code") in {"reader_connection_failed", "source_withdrawn"}:
                            entry.update(failed_at=time.time(), reader_args=reader_args)
                        audit["fetches"].append(entry)
                        if research:
                            research.task.fetches.append(dict(entry))
                    logger.info("NDT web fetch status=%s domain=%s code=%s error=%s", status, domain, diagnostics.get("code"), diagnostics.get("error"))
                    if cancelled:
                        raise asyncio.CancelledError
                    return result
                finally:
                    if research:
                        research.finish_call()

            scoped.append(copy_mcp_identity(original, StructuredTool(
                name=original.name,
                description=original.description + " Fetch exact public URLs from the assignment, this task's web_search results, or its successfully read web_fetch pages.",
                args_schema=research_tool_schema(original),
                coroutine=fetch if is_mcp_tool(original) else _coalesced_web_fetch(fetch, audit=audit),
                metadata=original.metadata,
            )))
        else:
            scoped.append(original)
    return scoped


_CHALLENGE_PROMPT = re.compile(
    r"(?:verify (?:that )?you are human|(?:please )?complete (?:the )?captcha|"
    r"(?:请完成|请先完成)(?:以下)?(?:安全|访问)验证(?:后继续(?:访问)?)?|"
    r"(?:当前正在对访问请求进行人机识别检测[，,]\s*)?向右滑动填充拼图|"
    r"captcha|安全验证|访问验证|人机识别检测|no content available|no content could be extracted from this page)",
    re.I,
)


def _readable_web_content(content: str) -> bool:
    """Reject reader error pages without discarding short valid source records."""
    prose = webpage_prose(content)
    if not prose:
        return False
    if re.search(r"(?im)^\s*(?:warning: target url returned error\b|(?:#{1,6}\s+|title:\s*)?(?:403 forbidden|access denied|just a moment\.{3})\s*$)", content[:1500]):
        return False
    # A prompt can be quoted in a real procedure. Reject a prompt-only body or
    # a challenge heading followed by an instruction, not mentions in prose.
    lines = [re.sub(r"</?(?:html|body|p|div)\b[^>]*>", "", line, flags=re.I).strip(" \t\r*.!。！")
             for line in prose.splitlines() if line.strip() and not re.match(r"^\s*#{1,6}\s", line)]
    prompts = [_CHALLENGE_PROMPT.fullmatch(line) for line in lines if line]
    challenge_heading = re.search(r"(?im)^(?:#{1,6}\s+|title:\s*)(?:captcha|安全验证|访问验证|web 应用防火墙)\s*$", content[:1500])
    return bool(prompts) and not (all(prompts) or challenge_heading and any(prompts))


def external_tools(app_config):
    tools = web_tools(app_config)
    # MCP servers are configured globally; without per-user grants only admins may receive them.
    user = get_current_user()
    if user is not None and getattr(user, "system_role", "user") == "admin" and ExtensionsConfig.from_file().get_enabled_mcp_servers():
        for tool in get_cached_mcp_tools():
            tag_mcp_tool(tool)
            tools.append(tool)
    seen = {"ndt_action", *TOOL_OPERATIONS, "ask_clarification"}
    for tool in tools:
        if tool.name in seen:
            raise ValueError(f"Duplicate NDT tool: {tool.name}")
        seen.add(tool.name)
    return tools
