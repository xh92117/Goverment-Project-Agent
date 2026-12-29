"""
Web Search Tool - Search the web using DuckDuckGo (no API key required).
"""

import json
import logging
import time

import httpx
from langchain.tools import tool

from deerflow.community.simple_web.tools import _valid_http_url
from deerflow.config import get_app_config

logger = logging.getLogger(__name__)

DEFAULT_BACKEND = "auto"
DEFAULT_REGION = "wt-wt"
DEFAULT_SAFESEARCH = "moderate"
DEFAULT_WIKIPEDIA_REGION = "us-en"
DEFAULT_MAX_RESULTS = 5
MAX_RESULTS = 20
DEFAULT_TIMEOUT = 30

WIKIPEDIA_BACKENDS = {"auto", "all", "wikipedia"}
WIKIPEDIA_LANGUAGE_ALIASES = {
    "jp": "ja",
    "kr": "ko",
    "tzh": "zh",
    "wt": "en",
}


def _bounded_int(value: object, default: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return default
    try:
        number = int(value)
    except ValueError:
        return default
    return min(number, maximum) if number > 0 else default


def _normalize_backend(backend: str | list[str] | tuple[str, ...] | None) -> str:
    if backend is None:
        return DEFAULT_BACKEND
    if isinstance(backend, (list, tuple)):
        return ",".join(str(part).strip() for part in backend if str(part).strip()) or DEFAULT_BACKEND
    return str(backend).strip() or DEFAULT_BACKEND


def _normalize_setting(value: str | None, default: str) -> str:
    return str(value).strip() if value else default


def _backend_includes_wikipedia(backend: str | list[str] | tuple[str, ...] | None) -> bool:
    backend = _normalize_backend(backend)
    return any(part.strip().lower() in WIKIPEDIA_BACKENDS for part in backend.split(","))


def _contains_codepoint(query: str, ranges: tuple[tuple[int, int], ...]) -> bool:
    return any(start <= ord(char) <= end for char in query for start, end in ranges)


def _infer_wikipedia_region(query: str) -> str:
    """Pick a valid Wikipedia language region when DDGS' worldwide region is used."""
    if _contains_codepoint(query, ((0x3040, 0x30FF), (0x31F0, 0x31FF))):
        return "jp-ja"
    if _contains_codepoint(query, ((0xAC00, 0xD7AF), (0x1100, 0x11FF), (0x3130, 0x318F))):
        return "kr-ko"
    if _contains_codepoint(query, ((0x3400, 0x9FFF),)):
        return "cn-zh"
    if _contains_codepoint(query, ((0x0400, 0x04FF),)):
        return "ru-ru"
    if _contains_codepoint(query, ((0x0370, 0x03FF),)):
        return "gr-el"
    if _contains_codepoint(query, ((0x0590, 0x05FF),)):
        return "il-he"
    if _contains_codepoint(query, ((0x0600, 0x06FF),)):
        return "xa-ar"
    return DEFAULT_WIKIPEDIA_REGION


def _resolve_ddgs_region(query: str, region: str | None, backend: str | list[str] | tuple[str, ...] | None) -> str:
    """
    DDGS' wikipedia engine treats the second part of region as a Wikipedia
    subdomain. Its default worldwide region, wt-wt, becomes wt.wikipedia.org.
    """
    normalized_region = _normalize_setting(region, DEFAULT_REGION).lower()
    if not _backend_includes_wikipedia(backend):
        return normalized_region

    if normalized_region == DEFAULT_REGION:
        return _infer_wikipedia_region(query)

    if "-" not in normalized_region:
        return DEFAULT_WIKIPEDIA_REGION

    country, language = normalized_region.split("-", 1)
    return f"{country}-{WIKIPEDIA_LANGUAGE_ALIASES.get(language, language)}"


def _search_text(
    query: str,
    max_results: int = 5,
    region: str | None = DEFAULT_REGION,
    safesearch: str | None = DEFAULT_SAFESEARCH,
    backend: str | list[str] | tuple[str, ...] | None = DEFAULT_BACKEND,
    timeout: int = DEFAULT_TIMEOUT,
) -> list[dict]:
    """
    Execute text search using DuckDuckGo.

    Args:
        query: Search keywords
        max_results: Maximum number of results
        region: Search region
        safesearch: Safe search level
        backend: DDGS backend(s), e.g. "auto", "duckduckgo", or "duckduckgo,brave"
        timeout: Request timeout in seconds

    Returns:
        List of search results
    """
    from ddgs import DDGS

    max_results = _bounded_int(max_results, DEFAULT_MAX_RESULTS, MAX_RESULTS)
    ddgs = DDGS(timeout=_bounded_int(timeout, DEFAULT_TIMEOUT, 120))
    backend = _normalize_backend(backend)
    safesearch = _normalize_setting(safesearch, DEFAULT_SAFESEARCH)
    effective_region = _resolve_ddgs_region(query, region, backend)
    results = ddgs.text(
        query,
        region=effective_region,
        safesearch=safesearch,
        max_results=max_results,
        backend=backend,
    )
    return list(results)[:max_results] if results else []


def _failure_reason(error: Exception) -> str:
    """Normalize DDGS' aggregate exceptions without treating unknown failures as empty."""
    try:
        from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException
    except ImportError:
        return "provider_failed"
    # An engine exception is wrapped as an Exception argument, even with identical text.
    # This sentinel can also follow an expired aggregate wait; the caller checks elapsed time.
    if type(error) is DDGSException and error.args == ("No results found.",):
        return "no_results"
    if type(error) is DDGSException and len(error.args) == 1 and isinstance(error.args[0], Exception):
        error = error.args[0]
    if isinstance(error, (TimeoutException, TimeoutError, httpx.TimeoutException)):
        return "provider_timeout"
    if isinstance(error, (ConnectionError, httpx.ConnectError)):
        return "provider_connection_failed"
    if isinstance(error, RatelimitException):
        return "provider_rate_limited"
    if isinstance(error, PermissionError):
        return "provider_permission_denied"
    return "provider_failed"


def web_search_options(query: str, max_results: int | None) -> dict:
    """Resolve provider options, including legacy configuration that only sets a cap."""
    config = get_app_config().get_tool_config("web_search")
    settings = config.model_extra if config is not None else {}
    legacy_limit = _bounded_int(settings.get("max_results"), DEFAULT_MAX_RESULTS, MAX_RESULTS)
    limit = legacy_limit if "max_results" in settings else MAX_RESULTS
    default = _bounded_int(settings.get("default_max_results"), legacy_limit, limit)
    backend = _normalize_backend(settings.get("backend"))
    return {
        "max_results": _bounded_int(max_results, default, limit),
        "region": _resolve_ddgs_region(query, settings.get("region"), backend),
        "safesearch": _normalize_setting(settings.get("safesearch"), DEFAULT_SAFESEARCH),
        "backend": backend,
        "timeout": _bounded_int(settings.get("timeout"), DEFAULT_TIMEOUT, 120),
    }


def _usable_results(rows: list[dict]) -> list[dict]:
    results = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = row.get("href", row.get("link", ""))
        if _valid_http_url(url):
            results.append({"title": row.get("title", ""), "url": url, "content": row.get("body", row.get("snippet", ""))})
    return results


@tool("web_search", parse_docstring=True)
def web_search_tool(query: str, max_results: int | None = None) -> str:
    """Search the web for information. Use this tool to find current information, news, articles, and facts from the internet.

    Args:
        query: Search keywords describing what you want to find. Be specific for better results.
        max_results: Requested result count, up to the configured limit and at most 20. Omit for the configured default.
    """
    options = web_search_options(query, max_results)
    backend, region, timeout = (options[name] for name in ("backend", "region", "timeout"))
    started = time.monotonic()
    results = []
    reason = None
    error_type = None
    try:
        results = _search_text(query=query, **options)
        normalized_results = _usable_results(results)
        if results and not normalized_results:
            # Aggregated hits do not identify their origin, so resolving relative URLs
            # would guess the destination. Auto mode can try one other search engine.
            remaining = int(timeout - (time.monotonic() - started))
            if backend in {"auto", "all"} and remaining > 0:
                backend = "bing"
                normalized_results = _usable_results(_search_text(query=query, **{**options, "backend": backend, "timeout": remaining}))
            if not normalized_results:
                reason = "provider_unusable_results"
    except Exception as exc:
        reason = _failure_reason(exc)
        error_type = type(exc).__name__
        if reason == "no_results" and time.monotonic() - started >= timeout:
            # DDGS can leave completed-late futures unconsumed and raise its empty sentinel.
            reason = "provider_timeout"
        if reason == "no_results" and results:
            reason = "provider_unusable_results"

    if reason and reason != "no_results":
        logger.warning("DDGS search failed (%s) backend=%s region=%s timeout=%s", reason, backend, region, timeout)
        return json.dumps({"status": "error", "code": "search_failed", "error": "Web search provider failed.",
                           "reason_code": reason, "error_type": error_type, "provider": "ddgs", "backend": backend, "region": region,
                           "next_action": "Provider failure is not evidence that information is absent. Read an already available relevant URL; do not repeatedly rephrase the query to retry a failed provider.",
                           "query": query, "total_results": 0, "results": []}, ensure_ascii=False)

    if not results:
        return json.dumps({"status": "no_results", "reason_code": "no_results", "query": query, "total_results": 0, "results": []}, ensure_ascii=False)

    output = {
        "status": "completed",
        "provider": "ddgs",
        "backend": backend,
        "region": region,
        "query": query,
        "total_results": len(normalized_results),
        "results": normalized_results,
    }

    return json.dumps(output, indent=2, ensure_ascii=False)
