"""Multi-source web search for Aya.

One aggregator, several providers:

- ``exa``       — the configured 9Router ``/v1/search`` media provider;
- ``ddg``       — DuckDuckGo Lite HTML, no key required;
- ``wikipedia`` — the public MediaWiki API (encyclopedic questions);
- ``arxiv``     — the arXiv Atom API (papers);
- ``browser``   — real Chromium through :class:`aya.tools.runtime.BrowserUse`,
                  used only when asked for because it is slow.

Every provider returns the same :class:`SearchHit` shape, so results can be
merged, de-duplicated and ranked regardless of where they came from.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, quote_plus, unquote

import httpx

LOGGER = logging.getLogger("aya.web_search")

USER_AGENT = (
    "Mozilla/5.0 (compatible; Aya/0.1; +https://github.com/superstilist/aya)"
)

DEFAULT_TIMEOUT = 20.0
MAX_RESULTS = 20

# Order matters: the first working provider supplies the top hits.
SOURCE_ORDER = ("openverse", "commons", "exa", "ddg", "wikipedia", "arxiv", "browser")
AUTO_SOURCES = ("exa", "ddg", "wikipedia")
AUTO_IMAGE_SOURCES = ("openverse", "commons")

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


@dataclass(slots=True)
class SearchHit:
    title: str
    url: str
    snippet: str = ""
    source: str = ""
    published: str = ""
    # Image search: ``url`` stays the direct asset so ``media_download`` can
    # fetch it; these two carry the provenance page and the raw asset.
    image_url: str = ""
    page_url: str = ""

    def to_dict(self) -> dict[str, str]:
        data = {
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "source": self.source,
            "published": self.published,
        }
        if self.image_url:
            data["image_url"] = self.image_url
        if self.page_url:
            data["page_url"] = self.page_url
        return data


def clean_text(value: Any, *, limit: int = 400) -> str:
    """Strip markup/collapse whitespace for a snippet."""
    text = _WS.sub(" ", _TAG.sub(" ", str(value or ""))).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


# --- transport helpers (patched in tests) -----------------------------------


async def _get_text(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    follow_redirects: bool = True,
) -> str:
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=follow_redirects
    ) as client:
        response = await client.get(url, params=params, headers=headers)
        response.raise_for_status()
        return response.text


async def _get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Any:
    text = await _get_text(url, params=params, headers=headers, timeout=timeout)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON from {url}: {exc}") from exc


def _router_base() -> tuple[str, dict[str, str]]:
    from aya.env_config import get_router_settings

    settings = get_router_settings()
    base = str(settings.endpoint or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        base = base.rsplit("/chat/completions", 1)[0]
    base = base.rsplit("/v1", 1)[0]
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if settings.api_key:
        headers["Authorization"] = f"Bearer {settings.api_key}"
    return base, headers


# --- providers --------------------------------------------------------------


async def exa_search(
    query: str,
    *,
    max_results: int = 8,
    search_type: str = "web",
    timeout: float = DEFAULT_TIMEOUT,
) -> list[SearchHit]:
    """Search through the 9Router Exa media provider."""
    base, headers = _router_base()
    if not base:
        raise RuntimeError("9Router endpoint is not configured")
    payload = {
        "model": "exa",
        "query": query,
        "search_type": search_type if search_type in {"web", "news"} else "web",
        "max_results": max(1, min(int(max_results), MAX_RESULTS)),
        "search_depth": "basic",
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            f"{base}/v1/search", json=payload, headers=headers
        )
        if response.status_code >= 300:
            raise RuntimeError(f"Exa HTTP {response.status_code}")
        data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Exa returned a non-object response")
    raw = data.get("results")
    if raw is None:
        raw = data.get("data")
    if not isinstance(raw, list):
        raise ValueError("Exa returned no results array")
    hits: list[SearchHit] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(
            item.get("url") or item.get("display_url") or item.get("link") or ""
        ).strip()
        title = clean_text(
            item.get("title") or item.get("display_url") or url or "Untitled"
        )
        snippet = clean_text(
            item.get("snippet")
            or item.get("text")
            or item.get("content")
            or item.get("description")
            or ""
        )
        published = clean_text(
            item.get("publishedDate")
            or item.get("published_at")
            or item.get("date")
            or "",
            limit=60,
        )
        if url:
            hits.append(
                SearchHit(title=title, url=url, snippet=snippet, source="exa", published=published)
            )
    return hits


def _decode_ddg_redirect(url: str) -> str:
    if "/l/" in url and "uddg=" in url:
        encoded = url.split("uddg=", 1)[1].split("&", 1)[0]
        return unquote(encoded)
    return url


async def ddg_search(
    query: str,
    *,
    max_results: int = 8,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[SearchHit]:
    """DuckDuckGo Lite — keyless fallback that works on plain HTTP."""
    html = await _get_text(
        "https://lite.duckduckgo.com/lite/",
        params={"q": query},
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
    )
    return parse_ddg_html(html, max_results=max_results)


def parse_ddg_html(html: str, *, max_results: int = 8) -> list[SearchHit]:
    """Extract results from DuckDuckGo Lite HTML."""
    hits: list[SearchHit] = []
    seen: set[str] = set()
    blocks = re.findall(
        r'<a[^>]+class="result-link"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        html,
        flags=re.DOTALL | re.IGNORECASE,
    )
    snippets = re.findall(
        r'class="result-snippet"[^>]*>(.*?)</(?:td|div)>',
        html,
        flags=re.DOTALL | re.IGNORECASE,
    )
    for index, (raw_url, raw_title) in enumerate(blocks[:max_results]):
        url = _decode_ddg_redirect(raw_url.strip())
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        title = clean_text(raw_title, limit=120) or url
        snippet = clean_text(snippets[index], limit=400) if index < len(snippets) else ""
        hits.append(SearchHit(title=title, url=url, snippet=snippet, source="ddg"))
    return hits


async def wikipedia_search(
    query: str,
    *,
    max_results: int = 5,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[SearchHit]:
    """Encyclopedic results from the MediaWiki API."""
    params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "format": "json",
        "srlimit": max(1, min(int(max_results), MAX_RESULTS)),
        "srprop": "snippet|timestamp|wordcount",
        "origin": "*",
    }
    data = await _get_json(
        "https://en.wikipedia.org/w/api.php",
        params=params,
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
    )
    rows = ((data or {}).get("query") or {}).get("search") or []
    hits: list[SearchHit] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = clean_text(row.get("title"), limit=160)
        if not title:
            continue
        page = quote(title.replace(" ", "_"))
        hits.append(
            SearchHit(
                title=title,
                url=f"https://en.wikipedia.org/wiki/{page}",
                snippet=clean_text(row.get("snippet")),
                source="wikipedia",
                published=clean_text(row.get("timestamp"), limit=40),
            )
        )
    return hits


OPENVERSE_API = "https://api.openverse.org/v1/images/"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"


async def openverse_search(
    query: str,
    *,
    max_results: int = 8,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[SearchHit]:
    """Keyless Openverse (CC-licensed image) search; returns direct image URLs."""
    params = {
        "q": query,
        "page_size": max(1, min(int(max_results), MAX_RESULTS)),
        "license_type": "commercial",
    }
    data = await _get_json(
        OPENVERSE_API,
        params=params,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        timeout=timeout,
    )
    return parse_openverse_images(data, max_results=max_results)


def parse_openverse_images(data: Any, *, max_results: int = 8) -> list[SearchHit]:
    """Parse an Openverse image response into hits."""
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    hits: list[SearchHit] = []
    for row in rows[:max_results]:
        if not isinstance(row, dict):
            continue
        direct = str(row.get("url") or row.get("thumbnail") or "").strip()
        if not direct.startswith(("http://", "https://")):
            continue
        page = str(row.get("foreign_landing_url") or "").strip()
        title = clean_text(row.get("title") or page or direct, limit=160)
        snippet = clean_text(
            row.get("creator") or row.get("license") or row.get("source") or ""
        )
        hits.append(
            SearchHit(
                title=title,
                url=direct,
                snippet=snippet,
                source="openverse",
                image_url=direct,
                page_url=page,
            )
        )
    return hits


async def commons_search(
    query: str,
    *,
    max_results: int = 8,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[SearchHit]:
    """Wikimedia Commons search; the MediaWiki API is keyless and stable."""
    params = {
        "action": "query",
        "generator": "search",
        "gsrsearch": f"filetype:bitmap {query}",
        "gsrnamespace": "6",
        "gsrlimit": max(1, min(int(max_results), MAX_RESULTS)),
        "prop": "imageinfo",
        "iiprop": "url|size|mime",
        "iiurlwidth": "1024",
        "format": "json",
        "origin": "*",
    }
    data = await _get_json(
        COMMONS_API,
        params=params,
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
    )
    return parse_commons_images(data, max_results=max_results)


def parse_commons_images(data: Any, *, max_results: int = 8) -> list[SearchHit]:
    """Parse ``generator=search`` + ``imageinfo`` into direct-image hits."""
    pages = (data.get("query") or {}).get("pages") if isinstance(data, dict) else None
    if not isinstance(pages, dict):
        return []
    hits: list[SearchHit] = []
    for page in list(pages.values())[:max_results]:
        if not isinstance(page, dict):
            continue
        info_list = page.get("imageinfo") or []
        info = info_list[0] if isinstance(info_list, list) and info_list else {}
        mime = str(info.get("mime") or "").lower()
        if mime and not mime.startswith("image/"):
            continue
        direct = str(info.get("url") or info.get("thumburl") or "").strip()
        if not direct.startswith(("http://", "https://")):
            continue
        title = clean_text(page.get("title") or direct, limit=160)
        page_url = str(info.get("descriptionurl") or "").strip()
        hits.append(
            SearchHit(
                title=title,
                url=direct,
                snippet=clean_text(mime, limit=60),
                source="commons",
                image_url=direct,
                page_url=page_url,
            )
        )
    return hits


async def arxiv_search(
    query: str,
    *,
    max_results: int = 5,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[SearchHit]:
    """Paper search through the arXiv Atom API."""
    xml = await _get_text(
        "https://export.arxiv.org/api/query",
        params={
            "search_query": f"all:{query}",
            "start": 0,
            "max_results": max(1, min(int(max_results), MAX_RESULTS)),
            "sortBy": "relevance",
            "sortOrder": "descending",
        },
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
    )
    return parse_arxiv_xml(xml, max_results=max_results)


def parse_arxiv_xml(xml: str, *, max_results: int = 5) -> list[SearchHit]:
    """Parse arXiv Atom entries without external XML dependencies."""
    hits: list[SearchHit] = []
    namespace = "{http://www.w3.org/2005/Atom}"
    try:
        import xml.etree.ElementTree as ET

        root = ET.fromstring(xml)
    except Exception as exc:  # noqa: BLE001 - malformed feed must not crash
        LOGGER.debug("arxiv feed parse failed: %s", exc)
        return hits
    for entry in root.findall(f"{namespace}entry")[:max_results]:
        identifier = (entry.findtext(f"{namespace}id") or "").strip()
        title = clean_text(entry.findtext(f"{namespace}title"), limit=200)
        summary = clean_text(entry.findtext(f"{namespace}summary"), limit=500)
        published = clean_text(entry.findtext(f"{namespace}published"), limit=40)
        if identifier:
            hits.append(
                SearchHit(
                    title=title or identifier,
                    url=identifier,
                    snippet=summary,
                    source="arxiv",
                    published=published,
                )
            )
    return hits


async def browser_search(
    query: str,
    *,
    max_results: int = 8,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[SearchHit]:
    """Real-browser search (Bing) for when the plain APIs are blocked."""
    from aya.tools.runtime import BrowserUse

    url = "https://www.bing.com/search?q=" + quote_plus(query)
    result = await BrowserUse().run({"action": "extract", "url": url})
    if not result.success:
        raise RuntimeError(result.error or "browser search failed")
    return parse_browser_text(str(result.output or ""), max_results=max_results)


def parse_browser_text(text: str, *, max_results: int = 8) -> list[SearchHit]:
    """Turn extracted search-engine text into hits (line-based, tolerant)."""
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for line in str(text or "").splitlines():
        match = re.search(r"https?://[^\s)\]>\"']+", line)
        if not match:
            continue
        url = match.group(0).rstrip(".,;")
        if url in seen or "bing.com" in url or "microsoft" in url:
            continue
        seen.add(url)
        title = clean_text(line[: match.start()] or url, limit=120)
        snippet = clean_text(line[match.end() :], limit=300)
        hits.append(SearchHit(title=title, url=url, snippet=snippet, source="browser"))
        if len(hits) >= max_results:
            break
    return hits


_PROVIDER_ALIASES = {
    "commons": "commons",
    "wikimedia": "commons",
    "wiki_images": "commons",
}

_PROVIDERS = {
    "openverse": openverse_search,
    "commons": commons_search,
    "exa": exa_search,
    "ddg": ddg_search,
    "duckduckgo": ddg_search,
    "wikipedia": wikipedia_search,
    "wiki": wikipedia_search,
    "arxiv": arxiv_search,
    "browser": browser_search,
}


def resolve_sources(value: Any) -> list[str]:
    """Map a user/tool ``sources`` argument onto provider names.

    ``image``/``images`` resolve to the image providers (Openverse + Commons),
    because a normal web search returns article pages, not direct assets.
    """
    raw = str(value or "auto").strip().lower()
    if raw in {"", "auto", "any", "all"}:
        return list(AUTO_SOURCES)
    names = [part.strip() for part in re.split(r"[,\s]+", raw) if part.strip()]
    resolved: list[str] = []
    for name in names:
        if name == "auto":
            resolved.extend(AUTO_SOURCES)
        elif name in _PROVIDER_ALIASES:
            provider = _PROVIDER_ALIASES[name]
            if provider not in resolved:
                resolved.append(provider)
        elif name in {"image", "images"}:
            for provider in AUTO_IMAGE_SOURCES:
                if provider not in resolved:
                    resolved.append(provider)
        elif name in _PROVIDERS and name not in resolved:
            resolved.append(name)
    return resolved


def _dedupe(hits: list[SearchHit]) -> list[SearchHit]:
    seen: set[str] = set()
    unique: list[SearchHit] = []
    for hit in hits:
        key = re.sub(r"#.*$", "", hit.url.strip().rstrip("/")).lower()
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(hit)
    return unique


async def aggregate_search(
    query: str,
    *,
    sources: Any = "auto",
    max_results: int = 8,
    search_type: str = "web",
    timeout: float = DEFAULT_TIMEOUT,
    include_errors: bool = False,
) -> dict[str, Any]:
    """Query several providers, merge and de-duplicate.

    Providers run concurrently; one failing source never sinks the others.
    ``search_type`` is forwarded only to providers that accept it (Exa).
    ``search_type='image'`` switches the default sources to image providers
    (Openverse + Wikimedia Commons) and returns direct asset URLs.
    """
    query = str(query or "").strip()
    if not query:
        raise ValueError("query is required")
    limit = max(1, min(int(max_results), MAX_RESULTS))
    raw_sources = str(sources or "auto").strip().lower()
    if search_type == "image" and raw_sources in {"", "auto", "any", "all"}:
        names = list(AUTO_IMAGE_SOURCES)
    else:
        names = resolve_sources(sources)
    errors: dict[str, str] = {}

    async def run(name: str) -> list[SearchHit]:
        provider = _PROVIDERS.get(name)
        if provider is None:
            errors[name] = "source is not available"
            return []
        kwargs: dict[str, Any] = {"max_results": limit, "timeout": timeout}
        try:
            parameters = inspect.signature(provider).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_search_type = "search_type" in parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        if accepts_search_type:
            kwargs["search_type"] = search_type
        try:
            hits = await provider(query, **kwargs)
            return [hit for hit in hits if hit.url]
        except Exception as exc:  # noqa: BLE001 - partial results beat no results
            errors[name] = str(exc)[:300]
            LOGGER.info("search source %s failed for %r: %s", name, query, exc)
            return []

    results = await asyncio.gather(*(run(name) for name in names))
    merged: list[SearchHit] = []
    for hits in results:
        merged.extend(hits)
    merged = _dedupe(merged)
    # Round-robin across providers so a strong first source cannot crowd out the
    # others entirely (e.g. Openverse filling every slot before Commons appears).
    grouped: dict[str, list[SearchHit]] = {}
    for hit in merged:
        grouped.setdefault(hit.source, []).append(hit)
    source_order = [name for name in SOURCE_ORDER if name in grouped] + [
        name for name in grouped if name not in SOURCE_ORDER
    ]
    interleaved: list[SearchHit] = []
    for index in range(max((len(rows) for rows in grouped.values()), default=0)):
        for name in source_order:
            rows = grouped[name]
            if index < len(rows):
                interleaved.append(rows[index])
    ordered = interleaved[:limit]
    used: list[str] = []
    for hit in ordered:
        if hit.source not in used:
            used.append(hit.source)
    payload: dict[str, Any] = {
        "query": query,
        "sources": [name for name in names if name in _PROVIDERS],
        "sources_used": used,
        "hits": [hit.to_dict() for hit in ordered],
    }
    if include_errors:
        payload["errors"] = errors
    return payload


def format_hits(payload: dict[str, Any], *, limit: int | None = None) -> str:
    """Render aggregated hits in the compact form models read best."""
    hits = payload.get("hits") or []
    if limit is not None:
        hits = hits[:limit]
    if not hits:
        return "No search results found."
    blocks: list[str] = []
    for index, hit in enumerate(hits, 1):
        parts = [
            f"{index}. {hit.get('title') or hit.get('url') or 'Untitled'}",
            f"   {hit.get('url', '')}",
        ]
        snippet = str(hit.get("snippet") or "").strip()
        if snippet:
            parts.append(f"   {snippet}")
        meta: list[str] = []
        source = str(hit.get("source") or "").strip()
        if source:
            meta.append(source)
        if str(hit.get("image_url") or "").strip():
            meta.append("image")
        published = str(hit.get("published") or "").strip()
        if published:
            meta.append(published[:10])
        if meta:
            parts.append(f"   [{ ' · '.join(meta) }]")
        blocks.append("\n".join(parts))
    return "\n\n".join(blocks)


__all__ = [
    "AUTO_IMAGE_SOURCES",
    "AUTO_SOURCES",
    "SOURCE_ORDER",
    "SearchHit",
    "aggregate_search",
    "arxiv_search",
    "browser_search",
    "clean_text",
    "commons_search",
    "ddg_search",
    "exa_search",
    "format_hits",
    "openverse_search",
    "parse_arxiv_xml",
    "parse_browser_text",
    "parse_commons_images",
    "parse_ddg_html",
    "parse_openverse_images",
    "resolve_sources",
    "wikipedia_search",
]
