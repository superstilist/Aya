"""Multi-source web search: providers, aggregator and tool wiring."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from aya.web_search import (
    SearchHit,
    aggregate_search,
    format_hits,
    parse_arxiv_xml,
    parse_browser_text,
    parse_commons_images,
    parse_ddg_html,
    parse_openverse_images,
    resolve_sources,
)

DDG_HTML = """
<html><body>
<a rel="nofollow" class="result-link" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa">First result</a>
<td class="result-snippet">A snippet about the first result</td>
<a rel="nofollow" class="result-link" href="https://example.org/b">Second result</a>
<td class="result-snippet">Another snippet</td>
</body></html>
"""

ARXIV_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2401.00001v1</id>
    <title>Attention Is All You Need, Revisited</title>
    <summary>  We revisit attention mechanisms. </summary>
    <published>2024-01-02T00:00:00Z</published>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/2401.00002v1</id>
    <title>Second Paper</title>
    <summary>More text.</summary>
    <published>2024-01-03T00:00:00Z</published>
  </entry>
</feed>
"""


@pytest.mark.parametrize(
    "value,expected",
    [
        ("auto", ["exa", "ddg", "wikipedia"]),
        ("", ["exa", "ddg", "wikipedia"]),
        ("all", ["exa", "ddg", "wikipedia"]),
        ("exa", ["exa"]),
        ("ddg,wikipedia", ["ddg", "wikipedia"]),
        ("arxiv", ["arxiv"]),
        ("browser", ["browser"]),
        ("image", ["openverse", "commons"]),
        ("images", ["openverse", "commons"]),
        ("openverse", ["openverse"]),
        ("commons", ["commons"]),
        ("wikimedia", ["commons"]),
        ("exa, exa, ddg", ["exa", "ddg"]),
        ("unknown", []),
    ],
)
def test_resolve_sources(value: str, expected: list[str]) -> None:
    assert resolve_sources(value) == expected


def test_parse_ddg_html_extracts_links_and_snippets() -> None:
    hits = parse_ddg_html(DDG_HTML)
    assert [hit.title for hit in hits] == ["First result", "Second result"]
    assert hits[0].url == "https://example.com/a"
    assert hits[0].snippet == "A snippet about the first result"
    assert hits[1].source == "ddg"


def test_parse_ddg_html_handles_redirect_without_query() -> None:
    html = (
        '<a class="result-link" href="/l/?uddg=https%3A%2F%2Fx.test%2Fy">X</a>'
        '<td class="result-snippet">S</td>'
    )
    hits = parse_ddg_html(html)
    assert hits[0].url == "https://x.test/y"


def test_parse_arxiv_xml_reads_entries() -> None:
    hits = parse_arxiv_xml(ARXIV_XML)
    assert len(hits) == 2
    assert hits[0].title == "Attention Is All You Need, Revisited"
    assert hits[0].url == "http://arxiv.org/abs/2401.00001v1"
    assert hits[0].snippet == "We revisit attention mechanisms."
    assert hits[0].source == "arxiv"
    assert hits[0].published.startswith("2024-01-02")


def test_parse_browser_text_skips_engine_urls() -> None:
    text = (
        "Bing Search Results\n"
        "Some title https://real.example/article more text\n"
        "https://www.bing.com/something engine link\n"
        "Another https://second.example/x tail\n"
    )
    hits = parse_browser_text(text)
    assert [hit.url for hit in hits] == [
        "https://real.example/article",
        "https://second.example/x",
    ]
    assert hits[0].source == "browser"


def test_format_hits_marks_sources() -> None:
    payload = {
        "hits": [
            {"title": "T", "url": "https://x.test", "snippet": "S", "source": "ddg"}
        ]
    }
    rendered = format_hits(payload)
    assert rendered.startswith("1. T")
    assert "https://x.test" in rendered
    assert "[ddg]" in rendered


OPVERSE_JSON = {
    "result_count": 2,
    "results": [
        {
            "title": "Anime catgirl",
            "url": "https://cdn.example/cat.jpg",
            "thumbnail": "https://cdn.example/cat_thumb.jpg",
            "foreign_landing_url": "https://example.com/page",
            "creator": "someone",
            "license": "CC0",
        },
        {
            "title": "No asset",
            "url": "",
            "thumbnail": "",
            "foreign_landing_url": "https://example.com/other",
        },
    ],
}

COMMONS_JSON = {
    "query": {
        "pages": {
            "1": {
                "title": "File:Catgirl.jpg",
                "imageinfo": [
                    {
                        "url": "https://upload.example/catgirl.jpg",
                        "descriptionurl": "https://commons.example/wiki/File:Catgirl.jpg",
                        "mime": "image/jpeg",
                        "size": 2048,
                    }
                ],
            },
            "2": {
                "title": "File:Clip.mp4",
                "imageinfo": [
                    {"url": "https://upload.example/clip.mp4", "mime": "video/mp4"}
                ],
            },
        }
    }
}


def test_parse_openverse_images_returns_direct_urls() -> None:
    hits = parse_openverse_images(OPVERSE_JSON)
    assert len(hits) == 1
    assert hits[0].url == "https://cdn.example/cat.jpg"
    assert hits[0].image_url == hits[0].url
    assert hits[0].page_url == "https://example.com/page"
    assert hits[0].source == "openverse"
    assert hits[0].title == "Anime catgirl"


def test_parse_commons_images_skips_non_images() -> None:
    hits = parse_commons_images(COMMONS_JSON)
    assert len(hits) == 1
    assert hits[0].url == "https://upload.example/catgirl.jpg"
    assert hits[0].page_url == "https://commons.example/wiki/File:Catgirl.jpg"
    assert hits[0].source == "commons"


def test_aggregate_search_image_uses_image_sources(monkeypatch) -> None:
    seen: dict[str, dict] = {}

    async def openverse(query, *, max_results=8, timeout=20.0):
        seen["openverse"] = {"max_results": max_results, "timeout": timeout}
        return [SearchHit(title="Cat", url="https://cdn.example/cat.jpg", source="openverse")]

    async def commons(query, *, max_results=8, timeout=20.0):
        seen["commons"] = {"max_results": max_results, "timeout": timeout}
        return [SearchHit(title="Cat 2", url="https://upload.example/cat2.jpg", source="commons")]

    monkeypatch.setattr(
        "aya.web_search._PROVIDERS", {"openverse": openverse, "commons": commons}
    )
    payload = asyncio.run(
        aggregate_search("anime catgirl", search_type="image", max_results=5)
    )
    assert payload["sources"] == ["openverse", "commons"]
    assert payload["sources_used"] == ["openverse", "commons"]
    assert [hit["url"] for hit in payload["hits"]] == [
        "https://cdn.example/cat.jpg",
        "https://upload.example/cat2.jpg",
    ]


def test_aggregate_search_image_interleaves_sources(monkeypatch) -> None:
    async def openverse(query, *, max_results=8, timeout=20.0):
        return [
            SearchHit(title=f"OV {index}", url=f"https://ov.test/{index}", source="openverse")
            for index in range(5)
        ]

    async def commons(query, *, max_results=8, timeout=20.0):
        return [
            SearchHit(title=f"CO {index}", url=f"https://co.test/{index}", source="commons")
            for index in range(3)
        ]

    monkeypatch.setattr(
        "aya.web_search._PROVIDERS", {"openverse": openverse, "commons": commons}
    )
    payload = asyncio.run(
        aggregate_search("anime catgirl", search_type="image", max_results=6)
    )
    sources = [hit["source"] for hit in payload["hits"]]
    # Commons must not be crowded out by Openverse's larger result set.
    assert "commons" in sources
    assert sources[:4] == ["openverse", "commons", "openverse", "commons"]


def test_web_search_tool_accepts_image_search_type(monkeypatch) -> None:
    from aya.tools.runtime import WebSearch

    seen: dict[str, Any] = {}

    async def fake_aggregate(query, **kwargs):
        seen.update(kwargs)
        return {
            "query": query,
            "sources_used": ["openverse"],
            "hits": [
                {
                    "title": "Cat",
                    "url": "https://cdn.example/cat.jpg",
                    "snippet": "",
                    "source": "openverse",
                    "image_url": "https://cdn.example/cat.jpg",
                }
            ],
        }

    monkeypatch.setattr("aya.web_search.aggregate_search", fake_aggregate)
    result = asyncio.run(
        WebSearch().run({"query": "anime catgirl", "search_type": "image"})
    )
    assert result.success, result.error
    assert seen["search_type"] == "image"
    assert "https://cdn.example/cat.jpg" in result.output


def test_aggregate_search_dedupes_and_orders(monkeypatch) -> None:
    async def exa(query, *, max_results=8, timeout=20.0):
        return [
            SearchHit(title="Exa", url="https://shared.test", source="exa"),
            SearchHit(title="Only Exa", url="https://exa.test", source="exa"),
        ]

    async def ddg(query, *, max_results=8, timeout=20.0):
        return [
            SearchHit(title="DDG", url="https://SHARED.test/", source="ddg"),
            SearchHit(title="Only DDG", url="https://ddg.test", source="ddg"),
        ]

    monkeypatch.setattr(
        "aya.web_search._PROVIDERS", {"exa": exa, "ddg": ddg, "wikipedia": exa}
    )
    payload = asyncio.run(
        aggregate_search("q", sources="exa,ddg", max_results=10)
    )
    urls = [hit["url"] for hit in payload["hits"]]
    assert urls.count("https://shared.test") + urls.count("https://SHARED.test/") == 1
    assert "https://exa.test" in urls
    assert "https://ddg.test" in urls


def test_aggregate_search_one_failure_isolated(monkeypatch) -> None:
    async def failing(query, *, max_results=8, timeout=20.0):
        raise RuntimeError("HTTP 503")

    async def good(query, *, max_results=8, timeout=20.0):
        return [SearchHit(title="Ok", url="https://ok.test", source="ddg")]

    monkeypatch.setattr(
        "aya.web_search._PROVIDERS", {"exa": failing, "ddg": good}
    )
    payload = asyncio.run(
        aggregate_search("q", sources="exa,ddg", max_results=5, include_errors=True)
    )
    assert [hit["url"] for hit in payload["hits"]] == ["https://ok.test"]
    assert "exa" in payload["errors"]


def test_aggregate_search_empty_query_rejected() -> None:
    with pytest.raises(ValueError):
        asyncio.run(aggregate_search("   ", sources="exa"))


def test_web_search_tool_passes_source_selection(monkeypatch) -> None:
    from aya.tools.runtime import WebSearch

    seen: dict[str, Any] = {}

    async def fake_aggregate(query, **kwargs):
        seen.update(kwargs)
        seen["query"] = query
        return {
            "query": query,
            "sources_used": ["arxiv"],
            "hits": [{"title": "P", "url": "https://p.test", "snippet": "", "source": "arxiv"}],
        }

    monkeypatch.setattr("aya.web_search.aggregate_search", fake_aggregate)
    result = asyncio.run(
        WebSearch().run({"query": "attention", "sources": "arxiv", "max_results": 3})
    )
    assert result.success, result.error
    assert seen["sources"] == "arxiv"
    assert seen["max_results"] == 3
    assert "https://p.test" in result.output


def test_web_fetch_falls_back_to_browser(monkeypatch) -> None:
    from aya.tools.runtime import WebFetch

    async def boom(self, url, headers=None):
        raise RuntimeError("connection refused")

    monkeypatch.setattr("httpx.AsyncClient.get", boom)
    monkeypatch.setattr(
        WebFetch,
        "_browser_extract",
        staticmethod(lambda url: asyncio.sleep(0, result="browser text")),
    )
    result = asyncio.run(WebFetch().run({"url": "https://blocked.test"}))
    assert result.success
    assert "browser text" in result.output


def test_aggregate_search_forwards_search_type_only_to_exa(monkeypatch) -> None:
    from aya.web_search import SearchHit

    seen: dict[str, dict] = {}

    async def exa(query, **kwargs):
        seen["exa"] = kwargs
        return [SearchHit(title="Exa", url="https://exa.test", source="exa")]

    async def ddg(query, *, max_results=8, timeout=20.0):
        seen["ddg"] = {"max_results": max_results, "timeout": timeout}
        return [SearchHit(title="DDG", url="https://ddg.test", source="ddg")]

    monkeypatch.setattr("aya.web_search._PROVIDERS", {"exa": exa, "ddg": ddg})
    payload = asyncio.run(
        aggregate_search("q", sources="exa,ddg", search_type="news", max_results=5)
    )
    assert seen["exa"]["search_type"] == "news"
    assert "search_type" not in seen["ddg"]
    assert payload["sources_used"] == ["exa", "ddg"]


def test_aggregate_search_dedupes_sources_used(monkeypatch) -> None:
    from aya.web_search import SearchHit

    async def exa(query, **kwargs):
        return [
            SearchHit(title="A", url="https://a.test", source="exa"),
            SearchHit(title="B", url="https://b.test", source="exa"),
        ]

    monkeypatch.setattr("aya.web_search._PROVIDERS", {"exa": exa})
    payload = asyncio.run(aggregate_search("q", sources="exa", max_results=5))
    assert payload["sources_used"] == ["exa"]


def test_deep_research_synthesizes_with_router_client(monkeypatch) -> None:
    from aya.tools import runtime

    async def fake_aggregate(query, **kwargs):
        return {
            "query": query,
            "sources_used": ["exa"],
            "hits": [{"title": "Page", "url": "https://page.test", "snippet": "s", "source": "exa"}],
        }

    class FakeFetch:
        async def run(self, arguments):
            return runtime.ToolResult(True, "page body")

    class FakeRouter:
        def __init__(self):
            self.calls = []

        async def chat(self, client, messages, **kwargs):
            self.calls.append((client, messages, kwargs))
            return {"choices": [{"message": {"content": "synthesized"}}]}

    router = FakeRouter()
    client = object()
    monkeypatch.setattr("aya.web_search.aggregate_search", fake_aggregate)
    monkeypatch.setattr(runtime, "WebFetch", FakeFetch)
    monkeypatch.setattr("aya.model_router.get_model_router", lambda: router)
    monkeypatch.setattr("aya.router_client.get_router_client", lambda: client)

    result = asyncio.run(runtime.DeepResearch().run({"query": "attention"}))
    assert result.success, result.error
    assert "synthesized" in result.output
    assert router.calls[0][0] is client
    assert "page body" in router.calls[0][1][0]["content"]


def test_deep_research_reports_source_failures(monkeypatch) -> None:
    from aya.tools import runtime

    async def fake_aggregate(query, **kwargs):
        return {"query": query, "sources_used": [], "hits": [], "errors": {"exa": "HTTP 503"}}

    monkeypatch.setattr("aya.web_search.aggregate_search", fake_aggregate)
    result = asyncio.run(runtime.DeepResearch().run({"query": "nothing"}))
    assert result.success
    assert "No web results found" in result.output
    assert "HTTP 503" in result.output


def test_web_fetch_browser_failure_reports_original_error(monkeypatch) -> None:
    from aya.tools.runtime import WebFetch

    async def boom(self, url, headers=None):
        raise RuntimeError("connection refused")

    async def no_browser(url):
        return None

    monkeypatch.setattr("httpx.AsyncClient.get", boom)
    monkeypatch.setattr(WebFetch, "_browser_extract", staticmethod(no_browser))
    result = asyncio.run(WebFetch().run({"url": "https://blocked.test"}))
    assert not result.success
    assert "connection refused" in result.error

