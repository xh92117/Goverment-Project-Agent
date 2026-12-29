"""Unit tests for the DDGS community web search tool."""

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from deerflow.community.ddg_search import tools


def test_resolve_ddgs_region_maps_worldwide_chinese_query_for_wikipedia() -> None:
    assert tools._resolve_ddgs_region("\u4e16\u754c\u676f\u65b0\u95fb 2026", "wt-wt", "auto") == "cn-zh"


def test_resolve_ddgs_region_uses_english_fallback_for_worldwide_query() -> None:
    assert tools._resolve_ddgs_region("latest world cup news", "wt-wt", "auto") == "us-en"


def test_resolve_ddgs_region_preserves_worldwide_for_non_wikipedia_backend() -> None:
    assert tools._resolve_ddgs_region("latest world cup news", "wt-wt", "duckduckgo") == "wt-wt"


def test_resolve_ddgs_region_maps_common_ddg_locale_aliases() -> None:
    assert tools._resolve_ddgs_region("\u65e5\u672c \u30cb\u30e5\u30fc\u30b9", "jp-jp", "auto") == "jp-ja"
    assert tools._resolve_ddgs_region("\ud55c\uad6d \ub274\uc2a4", "kr-kr", "auto") == "kr-ko"
    assert tools._resolve_ddgs_region("\u53f0\u7063\u65b0\u805e", "tw-tzh", "auto") == "tw-zh"


def test_search_text_passes_wikipedia_safe_region_to_ddgs(monkeypatch) -> None:
    calls = {}

    class FakeDDGS:
        def __init__(self, timeout: int) -> None:
            calls["timeout"] = timeout

        def text(self, query: str, **kwargs):
            calls["query"] = query
            calls.update(kwargs)
            return [{"title": "Result", "href": "https://example.com", "body": "Snippet"}]

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=FakeDDGS))

    results = tools._search_text("\u4e16\u754c\u676f\u65b0\u95fb 2026", backend="auto")

    assert results == [{"title": "Result", "href": "https://example.com", "body": "Snippet"}]
    assert calls["timeout"] == 30
    assert calls["region"] == "cn-zh"
    assert calls["backend"] == "auto"


def test_web_search_tool_reads_ddgs_options_from_config() -> None:
    with patch("deerflow.community.ddg_search.tools.get_app_config") as mock_config:
        tool_config = MagicMock()
        tool_config.model_extra = {
            "max_results": 3,
            "region": "us-en",
            "safesearch": "off",
            "backend": "auto",
        }
        mock_config.return_value.get_tool_config.return_value = tool_config

        with patch("deerflow.community.ddg_search.tools._search_text") as mock_search:
            mock_search.return_value = [{"title": "Result", "href": "https://example.com", "body": "Snippet"}]

            result = tools.web_search_tool.invoke({"query": "latest news", "max_results": 8})
            parsed = json.loads(result)

    assert parsed["total_results"] == 1
    mock_search.assert_called_once_with(
        query="latest news",
        max_results=3,
        region="us-en",
        safesearch="off",
        backend="auto",
        timeout=30,
    )


@pytest.mark.parametrize(("settings", "requested", "expected"), [
    ({}, None, 5), ({"max_results": 8}, None, 8), ({"max_results": 8}, 3, 3),
    ({"default_max_results": 3, "max_results": 12}, None, 3),
    ({"default_max_results": 3, "max_results": 12}, 10, 10),
    ({"default_max_results": 30, "max_results": 12}, None, 12),
])
def test_web_search_distinguishes_requested_count_from_configured_default_and_cap(monkeypatch, settings, requested, expected):
    config = SimpleNamespace(model_extra=settings)
    monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: config))
    with patch.object(tools, "_search_text", return_value=[]) as search:
        arguments = {"query": "public example"}
        if requested is not None:
            arguments["max_results"] = requested
        tools.web_search_tool.invoke(arguments)
    assert search.call_args.kwargs["max_results"] == expected


def test_search_text_bounds_requests_and_preserves_provider_order(monkeypatch) -> None:
    calls = {}
    provider_results = [{"title": str(i), "href": f"https://example.com/{i}", "body": "Snippet"} for i in range(25)]

    class FakeDDGS:
        def __init__(self, timeout):
            calls["timeout"] = timeout

        def text(self, query, **kwargs):
            calls.update(kwargs)
            return provider_results

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=FakeDDGS))
    results = tools._search_text("query", max_results=999, timeout=999, backend=["duckduckgo", "brave"])
    assert results == provider_results[:20]
    assert calls["max_results"] == 20
    assert calls["timeout"] == 120
    assert calls["backend"] == "duckduckgo,brave"


@pytest.mark.parametrize("value", [None, True, 0, -1, "invalid", 1.5])
def test_search_limits_reject_invalid_configuration(value) -> None:
    assert tools._bounded_int(value, 5, 20) == 5


def test_web_search_distinguishes_provider_failure_from_empty_results(monkeypatch, caplog) -> None:
    monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))

    def failed_search(**kwargs):
        raise RuntimeError("request failed with secret-api-key")

    monkeypatch.setattr(tools, "_search_text", failed_search)
    failure = json.loads(tools.web_search_tool.invoke({"query": "query"}))
    assert failure["status"] == "error"
    assert failure["code"] == "search_failed"
    assert "secret-api-key" not in json.dumps(failure) + caplog.text
    monkeypatch.setattr(tools, "_search_text", lambda **kwargs: [])
    empty = json.loads(tools.web_search_tool.invoke({"query": "query"}))
    assert empty["status"] == "no_results"
    assert empty["results"] == []
    assert "error" not in empty


@pytest.mark.parametrize("backend", ["auto", "brave"])
def test_unusable_ddgs_links_trigger_only_the_automatic_fallback(monkeypatch, backend):
    options = {"backend": backend, "region": "us-en", "timeout": 20, "max_results": 5, "safesearch": "moderate"}
    monkeypatch.setattr(tools, "web_search_options", lambda *_: options)
    times = iter((100, 103))
    monkeypatch.setattr(tools, "time", SimpleNamespace(monotonic=lambda: next(times)))
    with patch.object(tools, "_search_text", side_effect=[
        [{"title": "Opaque redirect", "href": "/go/unresolved"}],
        [{"title": "Original source", "href": "https://example.org/article"}],
    ]) as search:
        result = json.loads(tools.web_search_tool.invoke({"query": "public article"}))

    if backend == "auto":
        assert result["status"] == "completed"
        assert result["backend"] == "bing"
        assert [row["url"] for row in result["results"]] == ["https://example.org/article"]
        assert search.call_args_list[1].kwargs == {**options, "query": "public article", "backend": "bing", "timeout": 17}
    else:
        assert result["status"] == "error"
        assert result["reason_code"] == "provider_unusable_results"
        assert result["results"] == []
        assert search.call_count == 1
