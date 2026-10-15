import logging
import os
import threading
import time

import httpx

from deerflow.community.response_limits import ACCEPT_ENCODING, ResponseTooLarge, aread_response_text
from deerflow.community.simple_web.tools import _public_url_addresses, _run_blocking_to_completion

logger = logging.getLogger(__name__)

_api_key_warned = False
_connection_failures: dict[tuple[str | None, bool], float] = {}
_connection_lock = threading.Lock()


class JinaClient:
    async def crawl(self, url: str, return_format: str = "html", timeout: int = 10, proxy: str | None = None, trust_env: bool = False) -> str:
        global _api_key_warned
        # The provider performs its own fetch. Reject locally private DNS answers
        # before handing it the URL; this cannot pin the provider's DNS.
        await _run_blocking_to_completion(_public_url_addresses, url)
        route = (proxy, trust_env)
        with _connection_lock:
            failed_at = _connection_failures.get(route)
        if failed_at is not None and time.monotonic() - failed_at < 60:
            return "Error: Jina connection unavailable (provider_cooldown); use the direct reader fallback."
        headers = {
            "Content-Type": "application/json",
            "X-Return-Format": return_format,
            "X-Timeout": str(timeout),
            "Accept-Encoding": ACCEPT_ENCODING,
        }
        if os.getenv("JINA_API_KEY"):
            headers["Authorization"] = f"Bearer {os.getenv('JINA_API_KEY')}"
        elif not _api_key_warned:
            _api_key_warned = True
            logger.warning("Jina API key is not set. Provide your own key to access a higher rate limit. See https://jina.ai/reader for more information.")
        data = {"url": url}
        try:
            client_kwargs: dict[str, object] = {"trust_env": trust_env, "follow_redirects": False}
            if proxy:
                client_kwargs["proxy"] = proxy
            async with httpx.AsyncClient(**client_kwargs) as client:
                async with client.stream("POST", "https://r.jina.ai/", headers=headers, json=data,
                                         timeout=httpx.Timeout(timeout, connect=min(timeout, 5))) as response:
                    body = await aread_response_text(response)

            with _connection_lock:
                _connection_failures.pop(route, None)

            if response.status_code != 200:
                error_message = f"Jina API returned status {response.status_code}: {body}"
                logger.error(error_message)
                return f"Error: {error_message}"

            if not body or not body.strip():
                error_message = "Jina API returned empty response"
                logger.error(error_message)
                return f"Error: {error_message}"

            return body
        except ResponseTooLarge:
            # A second automatic download cannot resolve an oversized response.
            raise
        except Exception as e:
            if isinstance(e, (httpx.ConnectTimeout, httpx.ConnectError)):
                with _connection_lock:
                    _connection_failures[route] = time.monotonic()
            error_message = f"Request to Jina API failed: {type(e).__name__}: {e}"
            logger.warning(error_message)
            return f"Error: {error_message}"
