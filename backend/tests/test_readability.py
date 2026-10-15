"""Tests for readability extraction fallback behavior."""

import subprocess

import pytest

from deerflow.utils.readability import ReadabilityExtractor, _resolve_html_urls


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
        assert '<a href="https://example.com/docs/chapter.html">Chapter</a>' in html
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
