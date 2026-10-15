import asyncio
import logging
from urllib.parse import urlparse

from langchain.tools import tool

from deerflow.community.jina_ai.jina_client import JinaClient
from deerflow.community.simple_web.tools import _fetch_direct_text, _run_blocking_to_completion, _valid_http_url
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


async def _direct_fallback(url: str, limit: int, error: str) -> str:
    parsed = urlparse(url)
    try:
        content = await _run_blocking_to_completion(_fetch_direct_text, url, max_chars=limit, tool_name="web_fetch",
                                                   allowed_domains=[parsed.hostname], public=True)
        if not content.strip() or content.startswith("Error:"):
            return error + "\nPublic direct fallback returned no readable content."
        return content + "\n\n[Reader notice: source=public_direct; Jina reading failed; page content requires verification.]"
    except Exception as exc:
        logger.warning("Public direct fallback failed (%s)", type(exc).__name__)
        return error + f"\nPublic direct fallback failed ({type(exc).__name__}). Do not repeat the same URL immediately; report the reader failure or use an available alternative."


@tool("web_fetch", parse_docstring=True)
async def web_fetch_tool(url: str, max_chars: int | None = None) -> str:
    """Fetch page content using Jina, with automatic public direct fallback on failure.
    Only fetch EXACT URLs that have been provided directly by the user or have been returned in results from the web_search and web_fetch tools.
    This tool can NOT access content that requires authentication, such as private Google Docs or pages behind login walls.
    Do NOT add www. to URLs that do NOT have them.
    URLs must include the schema: https://example.com is a valid URL while example.com is an invalid URL.

    Args:
        url: The URL to fetch the contents of.
        max_chars: Maximum page-content characters, up to 60000 and the configured limit. Default is 12000 unless configured otherwise. Truncated pages include a separate reader notice.
    """
    if not _valid_http_url(url):
        return "Error: Only public HTTP(S) URLs without credentials or sensitive query parameters are allowed."
    jina_client = JinaClient()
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
    limit = min(max(1, _coerce_timeout(max_chars, default_max_chars)), configured_max_chars)
    timeout = max(1, min(timeout, 120))
    try:
        html_content = await jina_client.crawl(url, return_format="html", timeout=timeout, proxy=proxy, trust_env=trust_env)
    except (PermissionError, OSError):
        return "Error: The page URL could not be verified as a public HTTP(S) target."
    if isinstance(html_content, str) and html_content.startswith("Error:"):
        return await _direct_fallback(url, limit, html_content)
    if not isinstance(html_content, str) or not html_content.strip():
        return await _direct_fallback(url, limit, "Error: The reader returned no page content.")
    try:
        article = await asyncio.to_thread(readability_extractor.extract_article, html_content, url=url)
        if not article.html_content or not article.html_content.strip():
            return await _direct_fallback(url, limit, "Error: No readable content could be extracted from this page.")
        content = article.to_markdown(including_title=False).strip()
        if not content:
            return await _direct_fallback(url, limit, "Error: No readable content could be extracted from this page.")
        markdown = f"# {article.title}\n\n{content}"
        if len(markdown) > limit:
            return markdown[:limit] + f"\n\n[Reader notice: content truncated to {limit} characters.]"
        return markdown
    except Exception as exc:
        logger.warning("Page extraction failed (%s)", type(exc).__name__)
        return await _direct_fallback(url, limit, "Error: The page could not be converted to readable content.")
