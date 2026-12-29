"""Tests for readability extraction fallback behavior."""

import subprocess

import pytest

from deerflow.utils.readability import ReadabilityExtractor, _resolve_html_urls


def test_semantic_main_prevents_outer_navigation_from_consuming_the_page_body(monkeypatch):
    from deerflow.utils import readability

    extract = readability.simple_json_from_html_string
    monkeypatch.setattr(readability, "simple_json_from_html_string",
                        lambda html, **_: extract(html, use_readability=False))
    menu = "<p><a href='/index'>Browse the public material archive</a></p>" * 230
    page = ("<html><head><title>Public archive</title></head><body>"
            f"<section role='navigation'>{menu}</section>"
            "<main><h1>Register hours</h1><p>The service desk opens at 09:30.</p>"
            "<p><a href='hours'>Read the public schedule</a></p></main></body></html>")
    article = ReadabilityExtractor().extract_article(page, url="https://example.org/service/")
    text = article.to_markdown()
    assert "The service desk opens at 09:30." in text
    assert "https://example.org/service/hours" in text
    assert "Browse the public material archive" not in text


def test_extract_article_falls_back_when_readability_js_fails(monkeypatch):
    """When Node-based readability fails, extraction should fall back to Python mode."""

    calls: list[bool] = []

    def _fake_simple_json_from_html_string(html: str, use_readability: bool = False):
        calls.append(use_readability)
        if use_readability:
            raise subprocess.CalledProcessError(
                returncode=1,
                cmd=["node", "ExtractArticle.js"],
                stderr="boom",
            )
        return {"title": "Fallback Title", "content": "<p>Fallback Content</p>"}

    monkeypatch.setattr(
        "deerflow.utils.readability.simple_json_from_html_string",
        _fake_simple_json_from_html_string,
    )

    article = ReadabilityExtractor().extract_article("<html><body>test</body></html>")

    assert calls == [True, False]
    assert article.title == "Fallback Title"
    assert article.html_content == "<p>Fallback Content</p>"


def test_extract_article_re_raises_unexpected_exception(monkeypatch):
    """Unexpected errors should be surfaced instead of silently falling back."""

    calls: list[bool] = []

    def _fake_simple_json_from_html_string(html: str, use_readability: bool = False):
        calls.append(use_readability)
        if use_readability:
            raise RuntimeError("unexpected parser failure")
        return {"title": "Should Not Reach Fallback", "content": "<p>Fallback</p>"}

    monkeypatch.setattr(
        "deerflow.utils.readability.simple_json_from_html_string",
        _fake_simple_json_from_html_string,
    )

    with pytest.raises(RuntimeError, match="unexpected parser failure"):
        ReadabilityExtractor().extract_article("<html><body>test</body></html>")
    assert calls == [True]


def test_extract_article_resolves_links_using_html_base_before_extraction(monkeypatch):
    def extract(html, use_readability):
        assert '<a href="https://example.com/docs/chapter.html">Chapter ' in html
        assert '<img src="https://example.com/image.png">' in html
        return {"title": "Title", "content": '<a href="https://example.com/docs/chapter.html">Chapter</a>'}

    monkeypatch.setattr("deerflow.utils.readability.simple_json_from_html_string", extract)
    article = ReadabilityExtractor().extract_article(
        '<html><head><base href="/docs/"></head><body><a href="chapter.html">Chapter</a><img src="../image.png"></body></html>',
        url="https://example.com/source/page.html",
    )
    assert "[Chapter](https://example.com/docs/chapter.html)" in article.to_markdown()
    assert article.url == "https://example.com/source/page.html"


def test_link_resolution_preserves_examples_inside_text_elements():
    html = '<textarea><base href="https://other.example/"><a href="fake">code</a></textarea><a href="real">Real</a>'
    result = _resolve_html_urls(html, "https://example.com/docs/")
    assert '<a href="fake">code</a>' in result
    assert '<a href="https://example.com/docs/real">Real</a>' in result


def test_extract_article_preserves_empty_body_for_callers_to_detect(monkeypatch):
    monkeypatch.setattr("deerflow.utils.readability.simple_json_from_html_string", lambda *args, **kwargs: {"title": "Empty", "content": None})
    article = ReadabilityExtractor().extract_article("<html></html>")
    assert article.html_content == ""


@pytest.mark.parametrize("engine", ["python", "retained_anchor"])
def test_extraction_preserves_distinct_actual_destinations_and_cleans_markers(monkeypatch, engine):
    from bs4 import BeautifulSoup
    from readabilipy import simple_json_from_html_string

    def extract(html, **kwargs):
        if engine == "python":
            return simple_json_from_html_string(html, use_readability=False)
        return {"title": "Title", "content": html}
    monkeypatch.setattr("deerflow.utils.readability.simple_json_from_html_string", extract)
    html = ('<html><body><p><a href="first.html">Same label</a> and <a href="second.html">Same label</a></p>'
            '<a href="actual_(v2).html?lang=en&amp;view=full">Read https://example.org/short.htm here</a>'
            '<a href="plain.html">https://example.org/display</a></body></html>')
    article = ReadabilityExtractor().extract_article(html, url="https://example.org/docs/index.html")
    parsed = BeautifulSoup(article.html_content, "html.parser")
    assert [a["href"] for a in parsed.find_all("a")] == ["https://example.org/docs/first.html",
        "https://example.org/docs/second.html", "https://example.org/docs/actual_(v2).html?lang=en&view=full", "https://example.org/docs/plain.html"]
    assert all(a.get_text().strip() for a in parsed.find_all("a"))
    assert not parsed.find("a").find("a")
    assert "NDTLINK" not in article.html_content and "https://example.org/short.htm" not in article.to_markdown()


def test_only_retained_content_links_are_restored(monkeypatch):
    from bs4 import BeautifulSoup
    from readabilipy import simple_json_from_html_string

    def extract(html, **kwargs):
        tree = BeautifulSoup(html, "html.parser")
        tree.find(id="discarded").decompose()
        return simple_json_from_html_string(str(tree), use_readability=False)
    monkeypatch.setattr("deerflow.utils.readability.simple_json_from_html_string", extract)
    html = ('<main><a href="/kept">Shared label</a><div id="discarded"><a href="/discarded">Shared label</a></div></main>'
            '<nav><a href="/navigation">Navigation</a></nav><footer><a href="/footer">Footer</a></footer>'
            '<a href="javascript:alert(1)">Unsafe</a><a href="">Empty</a>')
    result = ReadabilityExtractor().extract_article(html, url="https://example.org/document").to_markdown()
    assert "https://example.org/kept" in result
    assert all(value not in result for value in ("/discarded", "/navigation", "/footer", "javascript:", "NDTLINK"))


def test_link_protection_preserves_source_spans_and_raw_examples():
    from deerflow.utils.readability import _LinkProtector

    html = '<!doctype html><!-- untouched --><textarea><a href="https://other.example/code">sample</a></textarea><p odd="A&B">Text<a href="https://example.org/real">Label</a></p>'
    parser = _LinkProtector(html)
    parser.feed(html)
    parser.close()
    protected = parser.result()
    assert len(parser.links) == 1
    for marker in parser.links:
        protected = protected.replace(" " + marker, "")
    assert protected == html


@pytest.mark.parametrize("element", ["iframe", "noembed", "noframes"])
def test_link_after_omitted_text_element_is_preserved(monkeypatch, element):
    from readabilipy import simple_json_from_html_string

    monkeypatch.setattr("deerflow.utils.readability.simple_json_from_html_string",
        lambda html, **kwargs: simple_json_from_html_string(html, use_readability=False))
    html = f'<{element}></{element}><p>Public body.</p><a href="https://example.org/detail">Details</a>'
    result = ReadabilityExtractor().extract_article(html).to_markdown()
    assert "https://example.org/detail" in result and "NDTLINK" not in result


@pytest.mark.parametrize("caption", ["<span>https</span>://example.org/short", "https&#58;//example.org/short"])
@pytest.mark.parametrize("href", ["/actual", "javascript:alert(1)", "", "mailto:someone@example.org"])
def test_caption_urls_never_create_a_second_destination(monkeypatch, caption, href):
    from readabilipy import simple_json_from_html_string

    from app.ndt.integrations import _public_urls

    monkeypatch.setattr("deerflow.utils.readability.simple_json_from_html_string",
        lambda html, **kwargs: simple_json_from_html_string(html, use_readability=False))
    result = ReadabilityExtractor().extract_article(f'<p>Visible body. <a href="{href}">{caption}</a></p>', url="https://example.org/current").to_markdown()
    assert _public_urls(result) == ({"https://example.org/actual"} if href == "/actual" else set())


@pytest.mark.parametrize("base", ["", '<base href="/other?edition=2">'])
def test_same_document_fragments_stay_local_without_collapsing_other_resources(monkeypatch, base):
    from bs4 import BeautifulSoup
    from readabilipy import simple_json_from_html_string

    monkeypatch.setattr("deerflow.utils.readability.simple_json_from_html_string",
        lambda html, **kwargs: simple_json_from_html_string(html, use_readability=False))
    html = f'<html><head>{base}</head><body><a href="#part">Part</a><a href="?edition=2#part">Other edition</a><a href="/different#part">Other page</a></body></html>'
    result = ReadabilityExtractor().extract_article(html, url="https://example.org/current?edition=1")
    links = [a["href"] for a in BeautifulSoup(result.html_content, "html.parser").find_all("a")]
    assert links == (["https://example.org/other?edition=2#part", "https://example.org/other?edition=2#part", "https://example.org/different#part"]
                     if base else ["#part", "https://example.org/current?edition=2#part", "https://example.org/different#part"])


def test_marker_shaped_original_text_is_not_removed(monkeypatch):
    from readabilipy import simple_json_from_html_string

    monkeypatch.setattr("deerflow.utils.readability.simple_json_from_html_string",
        lambda html, **kwargs: simple_json_from_html_string(html, use_readability=False))
    original = "NDTLINK" + "0" * 32
    result = ReadabilityExtractor().extract_article(f'<p>{original}</p><a href="https://example.org/real">Real</a>').to_markdown()
    assert original in result and "https://example.org/real" in result


@pytest.mark.parametrize("engine", ["python", "retained_anchor"])
def test_fragment_cannot_publish_an_embedded_external_url(monkeypatch, engine):
    from readabilipy import simple_json_from_html_string

    from app.ndt.integrations import _public_urls

    monkeypatch.setattr("deerflow.utils.readability.simple_json_from_html_string",
        lambda html, **kwargs: simple_json_from_html_string(html, use_readability=False) if engine == "python" else {"content": html})
    result = ReadabilityExtractor().extract_article('<p>Body <a href="#https://other.example/path">Section</a></p>', url="https://example.org/current").to_markdown()
    assert not _public_urls(result)
    assert "https%3A%2F%2Fother.example%2Fpath" in result


def test_retained_anchor_keeps_linked_image(monkeypatch):
    monkeypatch.setattr("deerflow.utils.readability.simple_json_from_html_string", lambda html, **kwargs: {"content": html})
    result = ReadabilityExtractor().extract_article('<a href="/detail"><img src="/photo.png" alt="diagram"></a>', url="https://example.org/current")
    assert {"type": "image_url", "image_url": {"url": "https://example.org/photo.png"}} in result.to_message()
    assert "https://example.org/detail" in result.to_markdown() and "NDTLINK" not in result.html_content


def test_unclosed_anchor_retains_destination_and_drops_display_url(monkeypatch):
    from readabilipy import simple_json_from_html_string

    from app.ndt.integrations import _public_urls

    monkeypatch.setattr("deerflow.utils.readability.simple_json_from_html_string",
        lambda html, **kwargs: simple_json_from_html_string(html, use_readability=False))
    result = ReadabilityExtractor().extract_article('<p>Article</p><a href="https://example.org/full">Read https://example.org/short').to_markdown()
    assert _public_urls(result) == {"https://example.org/full"} and "NDTLINK" not in result
