"""Public Baidu/Exa/Bing search and Jina reading without an agent shell."""

import asyncio
import base64
import json
import logging
import os
import re
from datetime import timedelta
from typing import Literal
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from langchain.tools import tool

from deerflow.community.response_limits import ACCEPT_ENCODING, ResponseTooLarge, aread_response_text
from deerflow.community.simple_web import tools as simple_web

logger = logging.getLogger(__name__)
EXA_ENDPOINT = "https://mcp.exa.ai/mcp"
BAIDU_ENDPOINT = "https://qianfan.baidubce.com/v2/ai_search/web_search"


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


def configured_search_engines():
    config = simple_web.get_app_config().get_tool_config("web_search")
    values = config.model_extra.get("providers", ["baidu", "exa", "bing_cn"]) if config else ["baidu", "exa", "bing_cn"]
    if not isinstance(values, list) or not values or any(value not in {"baidu", "exa", "bing_cn"} for value in values):
        raise ValueError("invalid_search_providers")
    return list(dict.fromkeys(values))


def available_search_engines():
    return [name for name in configured_search_engines() if name != "baidu" or os.getenv("BAIDU_SEARCH_API_KEY")]


async def _baidu_search(query: str, count: int, timeout: float, api_key: str):
    async with asyncio.timeout(timeout), httpx.AsyncClient(timeout=timeout, trust_env=simple_web._trust_env("web_search")) as client:
        response = await client.post(
            BAIDU_ENDPOINT,
            headers={"Authorization": f"Bearer {api_key}"},
            json={"messages": [{"role": "user", "content": query}], "search_source": "baidu_search_v2", "resource_type_filter": [{"type": "web", "top_k": count}]},
        )
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict) or payload.get("code") not in (None, 0, "0"):
        raise ValueError("baidu_search_error")
    references = payload.get("references")
    if not isinstance(references, list):
        raise ValueError("baidu_search_unrecognized_response")
    results = []
    seen = set()
    for item in references:
        if not isinstance(item, dict) or item.get("type") != "web":
            continue
        url = item.get("url")
        if not isinstance(url, str) or not simple_web._valid_http_url(url) or url in seen:
            continue
        seen.add(url)
        results.append({
            "title": str(item.get("title") or ""), "url": url,
            "content": str(item.get("content") or "")[:5000],
            "provider": "baidu", "domain": simple_web._domain(url),
        })
        if len(results) >= count:
            break
    return results


async def _bing_search(query, count, timeout):
    # Reuse the established parser, but never accept arbitrary navigation links.
    async with asyncio.timeout(timeout), httpx.AsyncClient(timeout=timeout, trust_env=simple_web._trust_env("web_search")) as client:
        search_url = str(httpx.URL("https://www.bing.com/search", params={"q": query, "ensearch": "0", "cc": "cn"}))
        for _ in range(3):
            response = await client.get(search_url, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6"})
            if not response.is_redirect:
                break
            target = urljoin(search_url, response.headers.get("location", ""))
            parsed = urlparse(target)
            if not simple_web._valid_http_url(target) or parsed.scheme != "https" or parsed.hostname not in {"www.bing.com", "cn.bing.com"} or parsed.path != "/search":
                raise ValueError("bing_search_redirect_rejected")
            search_url = target
        response.raise_for_status()
    body = response.text
    lower = body.lower()
    visible = simple_web._clean_text(body)[:3000].lower()
    if any(marker in visible for marker in ("captcha", "verify you are human", "请完成安全验证")):
        raise ValueError("bing_search_challenge")
    results = []
    for item in simple_web._extract_bing_results(body, count):
        url = item["url"]
        if simple_web._domain(url) in {"bing.com", "cn.bing.com"}:
            encoded = parse_qs(urlparse(url).query).get("u", [""])[0]
            if not encoded.startswith("a1"):
                continue
            try:
                url = base64.urlsafe_b64decode(encoded[2:] + "=" * (-len(encoded[2:]) % 4)).decode("utf-8")
            except (ValueError, UnicodeError):
                continue
        if simple_web._valid_http_url(url):
            results.append({**item, "url": url, "provider": "bing_cn", "domain": simple_web._domain(url)})
    if not results and not any(marker in lower for marker in ("there are no results for", "no results found", "没有找到相关结果", "找不到与")):
        raise ValueError("bing_search_unrecognized_response")
    return results


@tool("web_search", parse_docstring=True)
async def web_search_tool(query: str, max_results: int = 5, engine: Literal["auto", "baidu", "exa", "bing_cn"] = "auto") -> str:
    """Search public sources with one enabled Baidu, Exa or Bing CN provider per call.

    Args:
        query: Short public query; use exact identifiers and describe the desired source. Never include private project data.
        max_results: Maximum number of source results, from 1 to 10.
        engine: auto prefers configured Baidu when its API key is present, otherwise the next enabled provider. Select an available provider to change strategy after irrelevant results or service failure.
    """
    if not query.strip() or len(query) > 200 or "\n" in query:
        return json.dumps({"status": "rejected", "error": "invalid_public_query", "results": []})
    count = max(1, min(max_results, 10))
    providers = []
    provider = engine
    try:
        configured = configured_search_engines()
        providers = available_search_engines()
        if not providers:
            return json.dumps({"status": "rejected", "error": "baidu_search_api_key_missing", "available_providers": [], "results": []})
        provider = providers[0] if engine == "auto" else engine
        if provider not in providers:
            reason = "baidu_search_api_key_missing" if provider == "baidu" and provider in configured else "search_provider_disabled"
            return json.dumps({"status": "rejected", "error": reason, "available_providers": providers, "results": []})
        timeout = simple_web._timeout("web_search", 30)
        if provider == "baidu":
            results = await _baidu_search(query, count, timeout, os.environ["BAIDU_SEARCH_API_KEY"])
        elif provider == "exa":
            response = await _exa_search(query, count, timeout)
            results = _search_results(response, count)
        else:
            results = await _bing_search(query, count, timeout)
        payload = {"provider": provider, "status": "ok" if results else "no_results", "results": results}
    except Exception as exc:
        # Do not expose transport headers, proxy credentials, or remote instructions.
        reason = str(exc) if isinstance(exc, ValueError) and str(exc).startswith(("baidu_search_", "exa_", "bing_search_", "invalid_search_providers")) else type(exc).__name__
        payload = {"provider": provider, "status": "failed", "error": reason, "results": []}
        if isinstance(exc, httpx.HTTPStatusError):
            payload["http_status"] = exc.response.status_code
    payload["available_providers"] = providers
    logger.info("Agent-Reach search provider=%s status=%s results=%s error=%s", provider, payload["status"], len(payload["results"]), payload.get("error"))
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
    """Read a public source, preferring direct reads for known official catalog pages.

    Args:
        url: Exact public URL supplied by the user or returned by this task's search.
        max_chars: Maximum content characters to return, from 500 to 60000.
    """
    if not simple_web._valid_http_url(url):
        return json.dumps({"status": "rejected", "error": "invalid_public_url"})
    try:
        await simple_web._run_blocking_to_completion(simple_web._public_url_addresses, url)
    except (PermissionError, OSError):
        return json.dumps({"status": "rejected", "error": "invalid_public_url"})
    limit = max(500, min(max_chars, 60000))
    diagnostics = []
    parsed = urlparse(url)
    # These public metadata endpoints serve readable HTML. Avoid paying the
    # reader timeout on every catalog lookup; retain both validation and fallback.
    catalog_paths = {
        "openstd.samr.gov.cn": {"/bzgk/std/newGbInfo", "/bzgk/gb/newGbInfo"},
        "std.samr.gov.cn": {"/gb/search/gbDetailed"},
    }
    direct_first = parsed.path in catalog_paths.get(parsed.hostname, set())
    for provider in (("direct", "jina") if direct_first else ("jina", "direct")):
        try:
            if provider == "jina":
                async with httpx.AsyncClient(timeout=simple_web._timeout("web_fetch", 30), trust_env=simple_web._trust_env("web_fetch"), follow_redirects=False) as client:
                    async with client.stream("GET", "https://r.jina.ai/" + url, headers={"Accept": "text/plain", "Accept-Encoding": ACCEPT_ENCODING}) as response:
                        response.raise_for_status()
                        content = await aread_response_text(response)
            else:
                content = await simple_web._run_blocking_to_completion(simple_web._fetch_direct_text, url, max_chars=limit, tool_name="web_fetch")
            if not _readable_body(content):
                diagnostics.append({"provider": provider, "error": "unreadable_content"})
                continue
            payload = {"status": "ok", "provider": provider, "url": url, "content": content[:limit], "truncated": len(content) > limit, "diagnostics": diagnostics}
            break
        except ResponseTooLarge:
            diagnostics.append({"provider": provider, "error": "ResponseTooLarge"})
            payload = {"status": "failed", "url": url, "error": "page_unreadable", "diagnostics": diagnostics}
            break
        except Exception as exc:
            diagnostics.append({"provider": provider, "error": type(exc).__name__})
    else:
        payload = {"status": "failed", "url": url, "error": "page_unreadable", "diagnostics": diagnostics}
    logger.info("Agent-Reach fetch domain=%s status=%s diagnostics=%s", simple_web._domain(url), payload["status"], diagnostics)
    return json.dumps(payload, ensure_ascii=False)
