"""Explicit web tools and configured MCP servers for the NDT runtime."""

import asyncio
import json
import logging
import re
import threading
import time
from concurrent.futures import Future
from urllib.parse import urlparse

from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, StructuredTool, Tool

from deerflow.community.simple_web.tools import _valid_http_url
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp.cache import get_cached_mcp_tools
from deerflow.reflection import resolve_variable
from deerflow.runtime.user_context import get_current_user
from deerflow.tools.mcp_metadata import is_mcp_tool, tag_mcp_tool
from deerflow.tools.results import tool_result_outcome

WEB_TOOL_NAMES = {"web_search", "web_fetch"}
SANDBOX_TOOL_NAMES = {"bash", "ls", "glob", "grep", "read_file", "write_file", "str_replace"}
_ISOLATED_PROVIDERS = {
    "deerflow.community.aio_sandbox:AioSandboxProvider",
    "deerflow.community.aio_sandbox.aio_sandbox_provider:AioSandboxProvider",
}
logger = logging.getLogger(__name__)


class WebLookupUnavailable(RuntimeError):
    """The server has no configured public web search/fetch capability."""


def isolated_execution_enabled(app_config):
    # LocalSandboxProvider is a host filesystem adapter, not an isolation boundary.
    return app_config.sandbox.use in _ISOLATED_PROVIDERS


def temporary_tools(app_config, integrations=(), *, conversation_files=False):
    """Server-owned capability catalog; a generated role cannot expand it."""
    forbidden = {
        "ndt_action", "research_progress", "research_review", "report_source_review", "stage_progress", "ask_clarification", "task", "memory_search", "memory_get",
        "delegate", "delegate_temporary", "setup_agent", "update_agent", "skill_manage",
        "read_conversation_file", "write_conversation_file", "read_tool_output", *SANDBOX_TOOL_NAMES,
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
    for match in re.findall(r"https?://[^\s<>\"']+", text):
        url = match.rstrip(".,;:!?]}，。；：！？）】》")
        excess_closing = max(0, url.count(")") - url.count("("))
        trailing_closing = len(url) - len(url.rstrip(")"))
        if removable := min(excess_closing, trailing_closing):
            url = url[:-removable]
        if _valid_http_url(url):
            urls.add(url)
    return urls


async def _invoke_web_tool(tool, args):
    """Settle LangChain's sync worker before allowing its caller to cancel."""
    implementation = type(tool).ainvoke
    threaded = (
        implementation in (StructuredTool.ainvoke, Tool.ainvoke) and not tool.coroutine
        or implementation is BaseTool.ainvoke and type(tool)._arun is BaseTool._arun
    )
    if not threaded:
        return await tool.ainvoke(args), False, None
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
        return pending.result(), cancelled, None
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


def search_scoped_web_tools(selected, *, task: str = "", preferred_engines=(), audit=None, research=None):
    """Allow task URLs, search results and links returned by readable fetched pages."""
    if research is not None and audit is None:
        audit = research.audit
    approved_urls = research.task.approved_urls if research else set()
    approved_urls.update(_public_urls(task))
    scoped = []
    for original in selected:
        if original.name == "web_search":
            async def search(_tool=original, **kwargs):
                query = kwargs.get("query")
                if not isinstance(query, str) or not query.strip() or len(query) > 200 or "\n" in query:
                    if audit is not None:
                        audit["searches"].append({"status": "rejected", "reason": "invalid_public_query"})
                    return json.dumps({"error": "Use a short public search query without project data.", "results": []})
                fields = getattr(_tool.args_schema, "model_fields", {})
                if preferred_engines and "engines" in fields and not kwargs.get("engines"):
                    kwargs["engines"] = ",".join(preferred_engines)
                entry = {
                    "query": query.strip(),
                    "engines": kwargs.get("engines") or kwargs.get("engine"),
                    "status": "started",
                    "result_count": 0,
                }
                if research:
                    denied = research.take("web_search")
                    if denied:
                        return json.dumps({"status": "blocked", "reason": denied, "results": [], "next_action": "Submit research_progress with gaps and next_strategy; the orchestrator can renew this batch within the run budget."})
                started = time.monotonic()
                cancelled = False
                try:
                    if research:
                        await research.run.persist_budget_reservation()
                    result, cancelled, error = await _invoke_web_tool(_tool, kwargs)
                    if error is not None:
                        raise error
                except Exception as exc:
                    entry.update(status="failed", error_type=type(exc).__name__)
                    if audit is not None:
                        audit["searches"].append(entry)
                    if research:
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
                    results = [] if failed else [item for item in payload.get("results", [])
                                                 if isinstance(item, dict) and isinstance(item.get("url"), str) and _valid_http_url(item["url"])]
                    payload["results"] = results
                    approved_urls.update(item["url"] for item in results)
                    entry.update(
                        status=payload.get("status") or ("failed" if payload.get("error") else "completed"),
                        result_count=len(results),
                        reported_error=str(payload.get("error"))[:160] if payload.get("error") else None,
                        provider=payload.get("provider"),
                    )
                    if research:
                        from app.ndt.research import canonical_url
                        duplicates = 0
                        for item in results:
                            key = canonical_url(item["url"])
                            item["previously_seen"] = key in research.task.seen_urls
                            duplicates += int(item["previously_seen"])
                            research.task.seen_urls.add(key)
                        entry.update(duplicate_count=duplicates, new_url_count=len(results) - duplicates)
                        payload["research_feedback"] = {"duplicate_count": duplicates, "new_url_count": len(results) - duplicates,
                                                        "remaining_batch": dict(research.remaining), "note": "New URLs are candidates, not verified evidence. Check relevance; rewrite query or switch an available engine when unproductive."}
                    result = json.dumps(payload, ensure_ascii=False)
                except (TypeError, ValueError, KeyError):
                    entry.update(status="failed", reported_error="invalid_search_response")
                    result = json.dumps({"status": "failed", "error": "Search provider returned an unrecognized response.", "results": []})
                if audit is not None:
                    audit["searches"].append(entry)
                if research:
                    research.task.searches.append(dict(entry))
                logger.info("NDT web search status=%s engines=%s results=%s error=%s", entry["status"], entry["engines"], entry["result_count"], entry.get("reported_error"))
                if cancelled:
                    raise asyncio.CancelledError
                return result

            scoped.append(StructuredTool(
                name=original.name,
                description=original.description + " In this task, use a short public query of at most 200 characters; omit private project data.",
                args_schema=original.args_schema,
                coroutine=search,
                metadata=original.metadata,
            ))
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
                    return "Fetch blocked: use an exact public URL from this task, its search results, or a readable fetched page."
                if research:
                    if research.report or research.closed:
                        return json.dumps({"status": "blocked", "reason": "checkpoint_submitted"})
                    if not refresh:
                        previous = next((entry for entry in reversed(research.task.fetches)
                                         if entry.get("url") == url and entry.get("reader_args", {}) == reader_args), None)
                        if previous and previous.get("code") == "reader_connection_failed" and 0 <= time.time() - previous.get("failed_at", 0) < 60:
                            if audit is not None:
                                audit["fetches"].append({**previous, "cached_failure": True})
                            return json.dumps({"status": "failed", "code": "reader_connection_failed", "url": url,
                                               "error": previous.get("reported_error"), "cached_failure": True,
                                               "next_action": "This URL already failed with the same reader options. Report the blocker or use an available alternative; refresh=true explicitly retries."})
                    for source in reversed(list(research.task.evidence.values())):
                        fetched_at = source.get("fetched_at")
                        ttl = research.run.config.fetch_cache_ttl_seconds
                        fresh = isinstance(fetched_at, (int, float)) and ttl > 0 and 0 <= time.time() - fetched_at <= ttl
                        if source["url"] == url and not refresh and fresh and source.get("reader_args", {}) == reader_args:
                            if research.report or research.closed:
                                return json.dumps({"status": "blocked", "reason": "checkpoint_submitted"})
                            audit["fetches"].append({"url": url, "domain": domain, "reader_args": reader_args, "status": "ok", "cached_in_research": True,
                                                     "truncated": source.get("truncated", False)})
                            return json.dumps({"status": "ok", **source, "cached_in_research": True}, ensure_ascii=False)
                    denied = research.take("web_fetch")
                    if denied:
                        return json.dumps({"status": "blocked", "reason": denied, "next_action": "Submit research_progress with current evidence, gaps and next_strategy."})
                started = time.monotonic()
                cancelled = False
                try:
                    if research:
                        await research.run.persist_budget_reservation()
                    result, cancelled, error = await _invoke_web_tool(_tool, kwargs)
                    if error is not None:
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
                    except (TypeError, ValueError):
                        if isinstance(result, str) and result.startswith(("Fetch request failed:", "Error:", "Invalid URL:")):
                            status = "failed"
                            diagnostics["error"] = result[:500]
                            if any(marker in result for marker in ("ConnectTimeout", "ConnectError", "provider_cooldown")):
                                diagnostics.update(code="reader_connection_failed",
                                                   next_action="The reader connection failed. Check the reported fallback outcome; do not infer anti-bot protection "
                                                               "or retry the same URL. Report the failure or use an available alternative reader.")
                                if "Jina" in result:
                                    diagnostics["provider"] = "jina_ai"
                        elif isinstance(result, str):
                            content = result
                    if isinstance(content, str):
                        # Native readers append notices outside the body limit; keep
                        # their meaning even when the evidence body is bounded again.
                        diagnostics["truncated"] = diagnostics.get("truncated") is True or len(content) > 60000 or bool(re.search(
                            r"(?m)^\[Reader notice: content truncated to \d+ characters\.\]$|^\[truncated\]$", content
                        ))
                    readable = status in {"ok", "completed"} and isinstance(content, str) and _readable_web_content(content)
                    if readable:
                        approved_urls.update(_public_urls(content[:60000]))
                    if research:
                        evidence_id = None
                        if readable:
                            evidence_id = research.source(url, content[:60000], truncated=diagnostics.get("truncated", False), reader_args=reader_args)
                        elif status in {"ok", "completed"}:
                            status = "unreadable"
                        result = json.dumps({**diagnostics, "status": status, "url": url, "content": content[:60000] if isinstance(content, str) else "", "evidence_id": evidence_id,
                                             "duplicate_of": research.task.evidence[evidence_id].get("duplicate_of") if evidence_id else None}, ensure_ascii=False)
                    if audit is not None:
                        entry = {"url": url, "domain": domain, "reader_args": reader_args, "status": status, "truncated": diagnostics.get("truncated", False),
                                 "elapsed_ms": int((time.monotonic() - started) * 1000)}
                        if diagnostics.get("error"):
                            entry["reported_error"] = str(diagnostics["error"])[:500]
                        if diagnostics.get("code"):
                            entry["code"] = diagnostics["code"]
                        if diagnostics.get("code") == "reader_connection_failed":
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

            from pydantic import BaseModel, Field, create_model
            fetch_schema = original.args_schema
            if isinstance(fetch_schema, type) and issubclass(fetch_schema, BaseModel):
                fetch_schema = create_model("FreshWebFetch", __base__=fetch_schema,
                    refresh=(bool, Field(default=False, description="Fetch again and charge the request budget; use to verify changing or time-sensitive information.")))
            elif isinstance(fetch_schema, dict):
                fetch_schema = {**fetch_schema, "properties": {**fetch_schema.get("properties", {}),
                    "refresh": {"type": "boolean", "default": False, "description": "Fetch again to verify time-sensitive information."}}}
            scoped.append(StructuredTool(
                name=original.name,
                description=original.description + " Fetch exact public URLs from the assignment, this task's web_search results, or its successfully read web_fetch pages.",
                args_schema=fetch_schema,
                coroutine=fetch if is_mcp_tool(original) else _coalesced_web_fetch(fetch, audit=audit),
                metadata=original.metadata,
            ))
        else:
            scoped.append(original)
    return scoped


def _readable_web_content(content: str) -> bool:
    """Reject reader error pages without discarding short valid source records."""
    body = content.split("Markdown Content:", 1)[-1].strip()
    # Some providers return a title even when extraction has no body.
    prose = re.sub(r"(?m)^\s*#{1,6}\s+[^\n]*$|^\[Reader notice:[^\n]*\]$", "", body).strip()
    if not prose:
        return False
    prefix = (content[:1500] + body[:1500]).lower()
    return not any(marker in prefix for marker in (
        "verify you are human", "just a moment...", "captcha", "access denied",
        "403 forbidden", "web 应用防火墙", "人机识别检测", "向右滑动填充拼图",
        "warning: target url returned error", "请完成安全验证", "访问验证", "安全验证",
        "no content could be extracted from this page", "*no content available*",
    ))


def external_tools(app_config):
    tools = web_tools(app_config)
    # MCP servers are configured globally; without per-user grants only admins may receive them.
    user = get_current_user()
    if user is not None and getattr(user, "system_role", "user") == "admin" and ExtensionsConfig.from_file().get_enabled_mcp_servers():
        for tool in get_cached_mcp_tools():
            tag_mcp_tool(tool)
            tools.append(tool)
    seen = {"ndt_action", "ask_clarification"}
    for tool in tools:
        if tool.name in seen:
            raise ValueError(f"Duplicate NDT tool: {tool.name}")
        seen.add(tool.name)
    return tools
