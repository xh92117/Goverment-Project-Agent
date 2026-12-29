"""Find a versioned national standard in the issuing catalog before reading it."""

import re
from html import unescape

import httpx

from app.ndt.delivery_goals import catalog_record_identifier
from deerflow.community.response_limits import ACCEPT_ENCODING, read_response_text
from deerflow.community.simple_web.tools import _PublicDirectTransport

_HOST = "openstd.samr.gov.cn"
OFFICIAL_CATALOG_PROVIDER = "samr_catalog"
_CATALOG = re.compile(r"国家标准(?:的)?(?:官网|官方|全文公开系统)|\bopenstd\.samr\.gov\.cn\b", re.I)
_STANDARD = re.compile(r"(GB(?:/[TZ])?)(\d+(?:\.\d+)*-\d{4})")
_DETAIL_LINK = re.compile(
    r"""<a\b[^>]*\bonclick\s*=\s*["']\s*showInfo\(\s*["']([0-9a-f]{32})["']\s*\)\s*;?\s*["'][^>]*>([^<]+)</a\s*>""",
    re.I,
)


def official_catalog_query(task: str) -> str | None:
    """Only send the assigned public identifier, never the worker's whole query."""
    if not _CATALOG.search(task):
        return None
    hosts = set(re.findall(r"\b(?:openstd|std)\.samr\.gov\.cn\b", task, re.I))
    if hosts and _HOST not in {host.lower() for host in hosts}:
        return None
    match = _STANDARD.fullmatch(catalog_record_identifier(task) or "")
    return " ".join(match.groups()) if match else None


def official_catalog_search(query: str) -> dict:
    """Return only candidate links. The normal fetch and review must verify the fields."""
    try:
        with httpx.Client(timeout=8, follow_redirects=False, trust_env=False,
                          headers={"Accept-Encoding": ACCEPT_ENCODING},
                          transport=_PublicDirectTransport(limits=httpx.Limits(max_keepalive_connections=0))) as client:
            with client.stream("GET", f"https://{_HOST}/bzgk/std/std_list", params={"p.p2": query}) as response:
                response.raise_for_status()
                document = read_response_text(response)
    except (httpx.HTTPError, OSError, ValueError):
        return {"status": "error", "provider": OFFICIAL_CATALOG_PROVIDER, "reason_code": "official_catalog_unavailable",
                "error": "The official catalog search could not be read. Use another authorized discovery path.", "results": []}
    identifier = catalog_record_identifier(query)
    keys = {key.upper() for key, title in _DETAIL_LINK.findall(document)
            if catalog_record_identifier(unescape(title)) == identifier}
    results = [{"title": query, "url": f"https://{_HOST}/bzgk/std/newGbInfo?hcno={key}",
                "content": "Official catalog match. Fetch the detail page to verify the requested fields."}
               for key in sorted(keys)]
    return {"status": "completed" if results else "no_results", "provider": OFFICIAL_CATALOG_PROVIDER, "results": results}
