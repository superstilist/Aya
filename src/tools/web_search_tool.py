"""
Aya #web_search tool
Looks up current information online (kuni capability #7).
Gracefully degrades: if disabled or no backend, returns an honest message.
"""

import logging
from typing import Dict, Any

import httpx

from src.tools.registry import Tool
from config import get_config

logger = logging.getLogger("aya.tools.web_search")

_DDG_HTML = "https://html.duckduckgo.com/html/?q="

def register(registry, **kwargs):
    cfg = get_config()
    if not cfg.capabilities.web_search or not cfg.web_search.enabled:
        return
    registry.register(Tool(
        name="web_search",
        description="Search the web for current or factual information you do not know. Returns a short summary of results.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The search query"},
            },
            "required": ["query"],
        },
        handler=_handle,
        enabled=True,
    ))

async def _handle(query: str = "") -> str:
    cfg = get_config()
    if not query:
        return "Empty query; nothing searched."
    try:
        if cfg.web_search.provider == "duckduckgo":
            return await _duckduckgo(query)
        return f"[web_search] provider '{cfg.web_search.provider}' not implemented; treat as unknown."
    except Exception as e:
        logger.warning(f"web_search failed: {e}")
        return f"[web_search] could not search: {e}"

async def _duckduckgo(query: str) -> str:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.post(_DDG_HTML, data={"q": query},
                                 headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        html = resp.text
    snippets = []
    import re
    for m in re.finditer(r'class="result__snippet"[^>]*>(.*?)</a>', html, re.S):
        text = re.sub(r"<[^>]+>", "", m.group(1))
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            snippets.append(text)
        if len(snippets) >= 5:
            break
    if not snippets:
        return f"[web_search] no results found for: {query}"
    return "Web results for '" + query + "':\n" + "\n".join(f"- {s}" for s in snippets)
