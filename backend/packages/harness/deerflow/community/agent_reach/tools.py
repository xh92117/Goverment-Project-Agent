"""Use Agent-Reach's Exa MCP/Jina backends without granting agents a shell."""

import asyncio
import json
import logging
import re
from datetime import timedelta

import httpx
from langchain.tools import tool

from deerflow.community.simple_web import tools as simple_web

logger = logging.getLogger(__name__)
EXA_ENDPOINT = "https://mcp.exa.ai/mcp"


async def _exa_search(query: str, count: int, timeout: float):
    # The shipped MCP extra already supplies this SDK; no mcporter subprocess.
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    def client_factory(**kwargs):
        return httpx.AsyncClient(**kwargs, trust_env=simple_web._trust_env("web_search"))

    async with asyncio.timeout(timeout):
        async with streamablehttp_client(
            EXA_ENDPOINT, timeout=timeout, sse_read_timeout=timeout,
            httpx_client_factory=client_factory,
        ) as (reader, writer, _):
            async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=timeout)) as session:
                await session.initialize()
                return await session.call_tool("web_search_exa", {
                    "query": query,
                    "numResults": count,
                    "objective": "Find relevant primary sources matching the query, preserving exact identifiers and versions. Prefer official publications and return source URLs and factual excerpts.",
                })


def _search_results(response, count: int):
    if response.isError:
        raise ValueError("exa_tool_error")
    structured = response.structuredContent
    candidates = structured.get("results") if isinstance(structured, dict) else None
    if candidates is not None and not isinstance(candidates, list):
        raise ValueError("exa_unrecognized_response")
    if candidates is None:
        text = "\n".join(block.text for block in response.content if block.type == "text")
        # Exa's hosted MCP currently returns labeled text, not JSON results.
        candidates = []
        for block in re.split(r"(?m)^Title:\s*", text)[1:]:
            title, _, rest = block.partition("\n")
            match = re.search(r"(?m)^URL:\s*(https?://\S+)", rest)
            if match:
                candidates.append({"title": title.strip(), "url": match.group(1), "content": rest.strip()})
        if text.strip() and not candidates and not re.fullmatch(r"no (?:results|search results)(?: found)?[.!]?", text.strip(), re.I):
            raise ValueError("exa_unrecognized_response")
    results = []
    seen = set()
    for item in candidates:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not simple_web._valid_http_url(url) or url in seen:
            continue
        seen.add(url)
        results.append({
            "title": str(item.get("title") or ""), "url": url,
            "content": str(item.get("content") or item.get("text") or item.get("snippet") or "")[:5000],
            "provider": "exa", "domain": simple_web._domain(url),
        })
        if len(results) >= count:
            break
    return results


@tool("web_search", parse_docstring=True)
async def web_search_tool(query: str, max_results: int = 5) -> str:
    """Search public sources using Agent-Reach's Exa MCP backend.

    Args:
        query: Short public query; use exact identifiers and describe the desired source. Never include private project data.
        max_results: Maximum number of source results, from 1 to 10.
    """
    if not query.strip() or len(query) > 200 or "\n" in query:
        return json.dumps({"status": "rejected", "error": "invalid_public_query", "results": []})
    count = max(1, min(max_results, 10))
    try:
        response = await _exa_search(query, count, simple_web._timeout("web_search", 30))
        results = _search_results(response, count)
        payload = {"provider": "exa", "status": "ok" if results else "no_results", "results": results}
    except Exception as exc:
        # Do not expose transport headers, proxy credentials, or remote instructions.
        reason = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("exa_") else type(exc).__name__
        payload = {"provider": "exa", "status": "failed", "error": reason, "results": []}
    logger.info("Agent-Reach search provider=exa status=%s results=%s error=%s", payload["status"], len(payload["results"]), payload.get("error"))
    return json.dumps(payload, ensure_ascii=False)


def _readable_body(text: str) -> bool:
    body = text.split("Markdown Content:", 1)[-1].strip()
    if len(body) < 80:
        return False
    prefix = (text[:1500] + body[:1500]).lower()
    return not any(marker in prefix for marker in (
        "verify you are human", "just a moment...", "captcha", "access denied",
        "warning: target url returned error", "请完成安全验证", "访问验证", "安全验证",
    ))


@tool("web_fetch", parse_docstring=True)
async def web_fetch_tool(url: str, max_chars: int = 12000) -> str:
    """Read a public source using Agent-Reach's Jina Reader and official-page fallback.

    Args:
        url: Exact public URL supplied by the user or returned by this task's search.
        max_chars: Maximum content characters to return, from 500 to 60000.
    """
    if not simple_web._valid_http_url(url):
        return json.dumps({"status": "rejected", "error": "invalid_public_url"})
    limit = max(500, min(max_chars, 60000))
    diagnostics = []
    for provider in ("jina", "direct"):
        try:
            if provider == "jina":
                async with httpx.AsyncClient(timeout=simple_web._timeout("web_fetch", 30), trust_env=simple_web._trust_env("web_fetch")) as client:
                    response = await client.get("https://r.jina.ai/" + url, headers={"Accept": "text/plain"})
                    response.raise_for_status()
                    content = response.text
            else:
                content = await asyncio.to_thread(simple_web._fetch_direct_text, url, max_chars=limit, tool_name="web_fetch")
            if not _readable_body(content):
                diagnostics.append({"provider": provider, "error": "unreadable_content"})
                continue
            payload = {"status": "ok", "provider": provider, "url": url, "content": content[:limit], "truncated": len(content) > limit, "diagnostics": diagnostics}
            break
        except Exception as exc:
            diagnostics.append({"provider": provider, "error": type(exc).__name__})
    else:
        payload = {"status": "failed", "url": url, "error": "page_unreadable", "diagnostics": diagnostics}
    logger.info("Agent-Reach fetch domain=%s status=%s diagnostics=%s", simple_web._domain(url), payload["status"], diagnostics)
    return json.dumps(payload, ensure_ascii=False)
