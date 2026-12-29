"""Public-origin extraction preserves document structure without site rules."""
import asyncio
import threading
from types import SimpleNamespace

import httpx
import pytest

from deerflow.community.jina_ai import tools as reader
from deerflow.community.response_limits import ResponseTooLarge

URL = "https://example.org/public-document"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(reader, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    async def forbidden(*args, **kwargs):
        pytest.fail("Unexpected provider request")
    monkeypatch.setattr(reader.JinaClient, "crawl", forbidden)


@pytest.mark.anyio
@pytest.mark.parametrize("wrapper", ["", "article"])
async def test_origin_multiroot_sections_survive_before_cap(monkeypatch, wrapper):
    html = "<hr>".join(f"<pre>SECTION {i}\n" + ("Plain instructions. " * 20) + "</pre>" for i in range(4))
    if wrapper:
        html = f'<html><head><title>Public document</title></head><body><nav>Menu</nav><article>{html}</article></body></html>'
    monkeypatch.setattr(reader, "_fetch_direct_page", lambda *a, **k: (html, URL, "text/html"))
    content, artifact = await reader.web_fetch_tool.coroutine(URL)
    assert all(f"SECTION {i}" in content for i in range(4))
    assert not artifact["truncated"] and "source=public_origin" in content


@pytest.mark.anyio
async def test_origin_final_url_is_used_for_relative_links(monkeypatch):
    monkeypatch.setattr(reader, "_fetch_direct_page", lambda *a, **k: (
        '<html><body><p>Public instructions</p><a href="../detail.html">Details</a></body></html>',
        "https://example.org/catalog/current/index.html", "text/html"))
    content, _ = await reader.web_fetch_tool.coroutine(URL)
    assert "https://example.org/catalog/detail.html" in content


@pytest.mark.anyio
@pytest.mark.parametrize("media_type", ["text/plain", "application/json"])
async def test_origin_plain_response_is_not_interpreted_as_html(monkeypatch, media_type):
    body = 'Use literal <parameter> and a < b; {"kind":"example"}'
    monkeypatch.setattr(reader, "_fetch_direct_page", lambda *a, **k: (body, URL, media_type))
    _, artifact = await reader.web_fetch_tool.coroutine(URL)
    assert artifact["content"] == body


@pytest.mark.anyio
async def test_origin_cap_remains_explicit_and_unchanged(monkeypatch):
    monkeypatch.setattr(reader, "_fetch_direct_page", lambda *a, **k: ("x" * 13000, URL, "text/plain"))
    content, artifact = await reader.web_fetch_tool.coroutine(URL)
    assert len(artifact["content"]) == 12000 and artifact["truncated"]
    assert "content truncated to 12000 characters" in content


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["network", "empty", "parse"])
async def test_origin_failure_allows_one_provider_recovery(monkeypatch, failure):
    calls = []
    def origin(*args, **kwargs):
        calls.append("origin")
        if failure == "network":
            raise httpx.ConnectTimeout("private transport detail")
        return "" if failure == "empty" else "bad html", URL, "text/html"
    async def provider(*args, **kwargs):
        calls.append("provider")
        return "<p>RECOVERED BODY</p>"
    original = reader.readability_extractor.extract_article
    def extract(body, **kwargs):
        if body == "bad html":
            raise RuntimeError("private parser detail")
        return original(body, **kwargs)
    monkeypatch.setattr(reader, "_fetch_direct_page", origin)
    monkeypatch.setattr(reader.JinaClient, "crawl", provider)
    monkeypatch.setattr(reader.readability_extractor, "extract_article", extract)
    content, _ = await reader.web_fetch_tool.coroutine(URL)
    assert "RECOVERED BODY" in content and "source=jina_ai_recovery" in content
    assert calls == ["origin", "provider"] and "private" not in content


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["permission", "mime", "oversize", 401, 403, 407, 410])
async def test_origin_terminal_rejection_never_uses_provider(monkeypatch, failure):
    def origin(*args, **kwargs):
        if failure == "permission":
            raise PermissionError("private address")
        if failure == "mime":
            raise ValueError("binary document")
        if failure == "oversize":
            raise ResponseTooLarge("too large")
        response = httpx.Response(failure, request=httpx.Request("GET", URL))
        response.raise_for_status()
    monkeypatch.setattr(reader, "_fetch_direct_page", origin)
    if failure == "oversize":
        with pytest.raises(ResponseTooLarge):
            await reader.web_fetch_tool.coroutine(URL)
    else:
        content, artifact = await reader.web_fetch_tool.coroutine(URL)
        assert content.startswith("Error:") and artifact is None


@pytest.mark.parametrize("phase", ["transport", "extraction"])
def test_origin_cancel_waits_for_work_and_does_not_start_provider(monkeypatch, phase):
    entered, release = threading.Event(), threading.Event()
    def origin(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return "body", URL, "text/plain"
    if phase == "transport":
        monkeypatch.setattr(reader, "_fetch_direct_page", origin)
    else:
        from deerflow.utils.readability import Article

        monkeypatch.setattr(reader, "_fetch_direct_page", lambda *a, **k: ("<p>body</p>", URL, "text/html"))
        def extract(*args, **kwargs):
            origin()
            return Article("Title", "body")
        monkeypatch.setattr(reader.readability_extractor, "extract_article", extract)
    async def check():
        pending = asyncio.create_task(reader.web_fetch_tool.coroutine(URL))
        async with asyncio.timeout(5):
            while not entered.is_set():
                await asyncio.sleep(.01)
        pending.cancel()
        await asyncio.sleep(.01)
        assert not pending.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
    asyncio.run(check())


def test_cut_url_is_not_added_to_followup_fetch_authorization(monkeypatch):
    import json

    from test_ndt_adaptive_research import batch

    from app.ndt.integrations import _public_urls, search_scoped_web_tools
    from app.ndt.research import ResearchRun
    from deerflow.config.subagents_config import ResearchBudgetConfig

    destination = "https://example.org/" + "long-name-" * 20
    body = "Intro " + destination + " More text."
    calls = []
    def origin(*args, **kwargs):
        calls.append(args[0])
        return body, URL, "text/plain"
    monkeypatch.setattr(reader, "_fetch_direct_page", origin)
    current = batch(ResearchRun(ResearchBudgetConfig()))
    async def check():
        tool = search_scoped_web_tools([reader.web_fetch_tool], task=URL, research=current)[0]
        result = json.loads(await tool.ainvoke({"url": URL, "max_chars": 50}))
        assert result["truncated"] and not _public_urls(result["content"])
        assert "Fetch blocked" in await tool.ainvoke({"url": body[6:50]})
        assert calls == [URL]
    try:
        asyncio.run(check())
    finally:
        current.close()


@pytest.mark.parametrize("absolute_href", [False, True])
def test_infoquest_clipping_keeps_only_complete_followup_urls(monkeypatch, absolute_href):
    import json

    from test_ndt_adaptive_research import batch

    from app.ndt.integrations import _public_urls, search_scoped_web_tools
    from app.ndt.research import ResearchRun
    from deerflow.community.infoquest import tools as infoquest
    from deerflow.config.subagents_config import ResearchBudgetConfig

    complete = "https://example.org/complete.html"
    relative = "/" + "section-" * 140 + "target.pdf"
    destination = "https://example.org" + relative
    href = destination if absolute_href else relative
    html = ('<html><head><title>Public page</title></head><body><article>'
            '<p><a href="/complete.html">Complete document</a></p><p>'
            + "Public context sentence. " * 145
            + f'</p><p><a href="{href}">Long destination</a></p></article></body></html>')
    unsafe = infoquest.readability_extractor.extract_article(html, url=URL).to_markdown()[:4096]
    partial = [url for url in _public_urls(unsafe) if url != destination and destination.startswith(url)]
    assert len(partial) == 1
    calls = []

    def fetch(url):
        calls.append(url)
        return html if url == URL else "<p>Verified complete document content.</p>" * 8

    monkeypatch.setattr(infoquest, "_get_infoquest_client", lambda: SimpleNamespace(fetch=fetch))
    current = batch(ResearchRun(ResearchBudgetConfig()))

    async def check():
        wrapped = search_scoped_web_tools([infoquest.web_fetch_tool], task=URL, research=current)[0]
        result = json.loads(await wrapped.ainvoke({"url": URL}))
        assert _public_urls(result["content"]) == {complete}
        assert result["truncated"] is True and len(result["content"]) <= 4096
        assert "Fetch blocked" in await wrapped.ainvoke({"url": partial[0]})
        assert calls == [URL]
        followed = json.loads(await wrapped.ainvoke({"url": complete}))
        assert followed["status"] == "completed" and followed["truncated"] is False
        assert "Verified complete document content." in followed["content"]
        assert calls == [URL, complete]

    try:
        asyncio.run(check())
    finally:
        current.close()
