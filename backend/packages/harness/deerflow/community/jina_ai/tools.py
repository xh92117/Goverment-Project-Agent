import asyncio
import logging
from urllib.parse import urlparse

import httpx
from langchain.tools import tool

from deerflow.community.jina_ai.jina_client import JinaClient
from deerflow.community.response_limits import ResponseTooLarge, truncate_response_text
from deerflow.community.simple_web.tools import _fetch_direct_page, _run_blocking_to_completion, _valid_http_url
from deerflow.config import get_app_config
from deerflow.utils.readability import ReadabilityExtractor

readability_extractor = ReadabilityExtractor()
logger = logging.getLogger(__name__)
DEFAULT_MAX_CHARS = 12000
MAX_CHARS = 60000


def _coerce_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def _coerce_timeout(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    return default


def _coerce_proxy(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    proxy = value.strip()
    return proxy or None


def _page_result(content, *, notes=(), truncated=False):
    return "\n\n".join([content, *notes]), {"kind": "web_page", "status": "ok", "content": content,
                                          "reader_notes": list(notes), "truncated": truncated}


async def _extracted_page(body: str, url: str, content_type: str, limit: int, *, source: str) -> tuple[str, dict]:
    media_type = content_type.partition(";")[0].strip().lower()
    if media_type in {"", "text/html", "application/xhtml+xml"}:
        article = await _run_blocking_to_completion(readability_extractor.extract_article, body, url=url)
        if not article.html_content or not article.html_content.strip():
            raise ValueError("No readable page body")
        content = article.to_markdown(including_title=False).strip()
        if content:
            content = f"# {article.title}\n\n{content}"
    else:
        content = body.strip()
    if not content:
        raise ValueError("No readable page body")
    prefix, truncated = truncate_response_text(content, limit)
    notes = [f"[Reader notice: content truncated to {limit} characters.]"] if truncated else []
    notes.append(f"[Reader notice: source={source}; extracted page content requires verification.]")
    return _page_result(prefix, notes=notes, truncated=truncated)


@tool("web_fetch", parse_docstring=True, response_format="content_and_artifact")
async def web_fetch_tool(url: str, max_chars: int | None = None) -> tuple[str, dict | None]:
    """Read a public page from its origin, with one Jina recovery on reader failure.
    Only fetch EXACT URLs that have been provided directly by the user or have been returned in results from the web_search and web_fetch tools.
    This tool can NOT access content that requires authentication, such as private Google Docs or pages behind login walls.
    Do NOT add www. to URLs that do NOT have them.
    URLs must include the schema: https://example.com is a valid URL while example.com is an invalid URL.

    Args:
        url: The URL to fetch the contents of.
        max_chars: Requested page-content characters, up to the configured limit and at most 60000. Omit for the configured default. Truncated pages include a reader notice.
    """
    if not _valid_http_url(url):
        return "Error: Only public HTTP(S) URLs without credentials or sensitive query parameters are allowed.", None
    timeout = 10
    proxy = None
    trust_env = False
    configured_max_chars = MAX_CHARS
    default_max_chars = DEFAULT_MAX_CHARS
    config = get_app_config().get_tool_config("web_fetch")
    if config is not None:
        timeout = _coerce_timeout(config.model_extra.get("timeout"), timeout)
        proxy = _coerce_proxy(config.model_extra.get("proxy"))
        trust_env = _coerce_bool(config.model_extra.get("trust_env"), trust_env)
        if "max_chars" in config.model_extra:
            configured_max_chars = max(1, min(_coerce_timeout(config.model_extra["max_chars"], DEFAULT_MAX_CHARS), MAX_CHARS))
            default_max_chars = configured_max_chars
        default_max_chars = _coerce_timeout(config.model_extra.get("default_max_chars"), default_max_chars)
    limit = min(max(1, _coerce_timeout(max_chars, default_max_chars)), configured_max_chars)
    timeout = max(1, min(timeout, 120))
    async with asyncio.timeout(timeout):
        text, artifact = await _read_page(url, limit, timeout, proxy, trust_env)
    if artifact and artifact["truncated"] and limit < configured_max_chars:
        notes = [*artifact["reader_notes"],
                 f"[Reader notice: If required evidence is missing, try this same URL with max_chars={configured_max_chars} in the remaining budget.]"]
        return _page_result(artifact["content"], notes=notes, truncated=True)
    return text, artifact


async def _read_page(url, limit, timeout, proxy, trust_env):
    jina_client = JinaClient()
    try:
        body, final_url, content_type = await _run_blocking_to_completion(
            _fetch_direct_page, url, tool_name="web_fetch", allowed_domains=[urlparse(url).hostname], public=True)
    except ResponseTooLarge:
        raise
    except (PermissionError, ValueError):
        return "Error: The origin could not be read as an allowed public text page.", None
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {401, 403, 407, 410}:
            return f"Error: HTTP {exc.response.status_code}; origin access is unavailable or the resource was withdrawn.", None
        logger.warning("Public origin read failed (%s)", type(exc).__name__)
    except Exception as exc:
        logger.warning("Public origin read failed (%s)", type(exc).__name__)
    else:
        try:
            return await _extracted_page(body, final_url, content_type, limit, source="public_origin")
        except Exception as exc:
            logger.warning("Public origin extraction failed (%s)", type(exc).__name__)
    try:
        html_content = await jina_client.crawl(url, return_format="html", timeout=timeout, proxy=proxy, trust_env=trust_env)
    except (PermissionError, OSError):
        return "Error: The page URL could not be verified as a public HTTP(S) target.", None
    if isinstance(html_content, str) and html_content.startswith("Error:"):
        return html_content + "\nPublic origin reading and the reader recovery did not provide usable content.", None
    if not isinstance(html_content, str) or not html_content.strip():
        return "Error: The reader returned no page content after public origin reading failed.", None
    try:
        return await _extracted_page(html_content, url, "text/html", limit, source="jina_ai_recovery")
    except Exception as exc:
        logger.warning("Page extraction failed (%s)", type(exc).__name__)
        return "Error: No readable content could be extracted after public origin reading and reader recovery.", None
