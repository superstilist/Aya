"""Tool registry and execution runtime for Aya.

Tools are exposed to the model via the system prompt (markdown documentation in
aya/tools/*.md). When the model wants to use a tool, it emits an XML tool call:

    <tool name="tool_name">
    <args>{"key": "value"}</args>
    </tool>

The server parses these calls, executes them, and feeds results back for a
final natural-language response.
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import tempfile
import textwrap
import time
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterator

import httpx

LOGGER = logging.getLogger("aya.tools")
_PROJECT_ROOT = Path(__file__).parent.parent.parent.resolve()
USER_AGENT = (
    "Mozilla/5.0 (compatible; Aya/0.1; +https://github.com/superstilist/aya)"
)

_ALLOWED_FILE_ROOTS: set[Path] = {
    _PROJECT_ROOT / "aya",
    _PROJECT_ROOT / "data",
    _PROJECT_ROOT / "config",
}

_TOOL_DOCS_DIR = Path(__file__).parent


from aya_sdk.tools import (
    AliasTool,
    FunctionTool,
    Tool,
    ToolRegistry as _BaseToolRegistry,
    ToolResult,
    set_local_registry,
)


class ToolRegistry(_BaseToolRegistry):
    """Aya tool registry backed by ``aya_sdk.ToolRegistry``."""

    def __init__(self) -> None:
        super().__init__(docs_dir=_TOOL_DOCS_DIR)


def _load_tool_docs() -> str:
    """Load tool documentation from the tools.md file."""
    doc_path = _TOOL_DOCS_DIR / "tools.md"
    if doc_path.exists():
        try:
            return doc_path.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    return ""


class DiaryCreateWrite(Tool):
    name = "diary_create_write"
    description = "Save a memory, observation, thought, preference, or fact to long-term memory (Qdrant vector store). Indexed automatically with Gemini embeddings for semantic retrieval. Provide `text` (and optional `title`)."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        text = str(arguments.get("text", "")).strip()
        if not text:
            return ToolResult(False, "", "text is required and must not be empty")

        title = str(arguments.get("title", "")).strip() or "Memory"
        if not text.startswith("# Aya's Diary"):
            now_dt = datetime.now(timezone.utc)
            date_str = now_dt.strftime("%Y-%m-%d")
            time_str = now_dt.strftime("%H:%M UTC")
            formatted = f"# Aya's Diary\n\n## {date_str}\n\n### {title}\n\n*{time_str}*\n\n{text}\n\n---"
        else:
            formatted = text

        try:
            import difflib

            from aya.memory.diary import get_default_engine

            engine = get_default_engine()

            # Hard duplicate check: exact near-identical text already stored -> avoid duplicate
            for existing in engine.storage.list_recent(limit=30):
                if not existing.text:
                    continue
                ratio = difflib.SequenceMatcher(None, existing.text.strip(), formatted.strip()).ratio()
                if ratio > 0.95:
                    return ToolResult(
                        False,
                        "",
                        f"Entry already exists (ID: {existing.entry_id}). Use diary_edit_write to update it.",
                    )

            entry = await engine.add_async(formatted, source="tool_diary_create")
            index_error = str(getattr(engine.index, "last_error", "") or "").strip()
            if index_error:
                return ToolResult(
                    True,
                    f"Memory saved to diary (ID: {entry.entry_id}). "
                    f"Indexing deferred: {index_error}",
                )
            return ToolResult(
                True,
                f"Memory saved to diary and indexed (ID: {entry.entry_id}).",
            )
        except Exception as exc:
            LOGGER.error("diary_create_write failed: %s", exc)
            return ToolResult(False, "", str(exc))


class DiaryEditWrite(Tool):
    name = "diary_edit_write"
    description = "Edit an existing diary entry by ID. APPENDS new content to the existing entry — never replaces the whole file. Provide only the new section text, not the full entry."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        entry_id = str(arguments.get("entry_id", "")).strip()
        text = str(arguments.get("text", "")).strip()
        if not entry_id:
            return ToolResult(False, "", "entry_id is required")
        if not text:
            return ToolResult(False, "", "text is required and must not be empty")
        if "[TODO]" in text or "[write later]" in text:
            return ToolResult(False, "", "Diary entries must be complete. No placeholders allowed.")
        try:
            from aya.memory.diary import get_default_engine

            engine = get_default_engine()
            existing = engine.storage.load(entry_id)
            if existing is None:
                return ToolResult(False, "", f"Diary entry {entry_id} not found")
            new_section = text.strip()
            if not new_section.startswith("---"):
                new_section = "---\n" + new_section
            existing.text = existing.text.strip() + "\n\n" + new_section
            existing.updated_at = datetime.now(timezone.utc).timestamp()
            engine.storage.save(existing)
            await engine.index_entries([existing], force=True)
            return ToolResult(True, f"Diary entry {entry_id} updated, new section appended")
        except Exception as exc:
            LOGGER.error("diary_edit_write failed: %s", exc)
            return ToolResult(False, "", str(exc))


class DiaryDelete(Tool):
    name = "diary_delete"
    description = "Delete a diary entry by ID."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        entry_id = str(arguments.get("entry_id", "")).strip()
        if not entry_id:
            return ToolResult(False, "", "entry_id is required")
        try:
            from aya.memory.diary import get_default_engine

            ok = await get_default_engine().delete_async(entry_id)
            if ok:
                return ToolResult(True, f"Diary entry {entry_id} deleted")
            return ToolResult(False, "", f"Diary entry {entry_id} not found")
        except Exception as exc:
            LOGGER.error("diary_delete failed: %s", exc)
            return ToolResult(False, "", str(exc))


class DiaryRead(Tool):
    name = "diary_read"
    description = "Search and read diary entries by topic or keyword."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        query = str(arguments.get("query", "")).strip()
        top_k = int(arguments.get("top_k", 5))
        if not query:
            return ToolResult(False, "", "query is required")
        try:
            from aya.memory.diary import get_default_engine

            results = await get_default_engine().query(query, top_k=top_k)
            if not results:
                return ToolResult(True, "No matching diary entries found.")
            lines: list[str] = []
            for r in results:
                lines.append(f"[{r.entry.entry_id}] (score: {r.final_score:.2f})\n{r.entry.text.strip()}\n")
            return ToolResult(True, "\n---\n".join(lines))
        except Exception as exc:
            LOGGER.error("diary_read failed: %s", exc)
            return ToolResult(False, "", str(exc))


class DiarySearchSimilar(Tool):
    name = "diary_search_similar"
    description = "Search diary for entries similar to a given text. Use this before writing to check for duplicates, or to find related memories."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        text = str(arguments.get("text", "")).strip()
        threshold = float(arguments.get("threshold", 0.6))
        if not text:
            return ToolResult(False, "", "text is required")
        try:
            from aya.memory.diary import get_default_engine

            results = await get_default_engine().query(
                text, top_k=5, threshold=threshold
            )
            if not results:
                return ToolResult(True, "No similar diary entries found.")
            lines: list[str] = []
            for r in results:
                lines.append(f"[{r.entry.entry_id}] (similarity: {r.similarity:.2f}, score: {r.final_score:.2f})\n{r.entry.text.strip()}\n")
            return ToolResult(True, "\n---\n".join(lines))
        except Exception as exc:
            LOGGER.error("diary_search_similar failed: %s", exc)
            return ToolResult(False, "", str(exc))


class DiaryResearch(Tool):
    name = "diary_research"
    description = "Deep research across your diary: analyze themes, patterns, emotional arcs, and connections between entries. Uses AI to synthesize insights from multiple diary entries."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        query = str(arguments.get("query", "")).strip()
        depth = str(arguments.get("depth", "medium"))
        if not query:
            return ToolResult(False, "", "query is required")
        try:
            from aya.memory.diary import get_default_engine

            results = await get_default_engine().query(
                query, top_k=10 if depth == "deep" else 5, threshold=0.3
            )
            if not results:
                return ToolResult(True, f"No diary entries found related to: {query}")
            
            entries_text = "\n\n---\n\n".join(
                f"[{r.entry.entry_id}] (score: {r.final_score:.2f})\n{r.entry.text.strip()}"
                for r in results
            )
            
            from aya.router_client import get_router_client

            client = get_router_client()
            if not client.model:
                return ToolResult(True, f"Found {len(results)} diary entries:\n\n{entries_text}")
            
            synthesis_prompt = (
                f"Research query: {query}\n\n"
                f"Diary entries:\n{entries_text}\n\n"
                "Analyze these diary entries and provide deep insights:\n"
                "1. Key themes and patterns across entries\n"
                "2. Emotional arcs or changes over time\n"
                "3. Connections between different entries\n"
                "4. What this reveals about Aya's thoughts, growth, or concerns\n"
                "5. Any contradictions or evolution in thinking\n"
                "6. Suggestions for what to explore further\n\n"
                "Be analytical but empathetic. This is Aya's inner world."
            )
            result = await client.chat(
                [{"role": "user", "content": synthesis_prompt}],
                temperature=0.4,
                max_tokens=1024,
            )
            if result.get("error"):
                return ToolResult(True, f"Found {len(results)} diary entries (synthesis failed):\n\n{entries_text}")
            content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
            if not content:
                return ToolResult(True, f"Found {len(results)} diary entries (empty synthesis):\n\n{entries_text}")
            return ToolResult(True, f"[Diary Research: {query}]\n\n{content}\n\n---\nRaw entries:\n{entries_text}")
        except Exception as exc:
            LOGGER.error("diary_research failed: %s", exc)
            return ToolResult(False, "", str(exc))


class WeatherFetch(Tool):
    name = "weather_fetch"
    description = "Get current weather for a location using Open-Meteo (free, no API key)."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        latitude = arguments.get("latitude")
        longitude = arguments.get("longitude")
        if latitude is None or longitude is None:
            return ToolResult(False, "", "latitude and longitude are required")
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                params = {
                    "latitude": float(latitude),
                    "longitude": float(longitude),
                    "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m",
                    "timezone": "auto",
                }
                resp = await client.get("https://api.open-meteo.com/v1/forecast", params=params)
                if resp.status_code >= 300:
                    return ToolResult(False, "", f"Weather API error: {resp.status_code}")
                data = resp.json()
                current = data.get("current", {})
                temp = current.get("temperature_2m", "N/A")
                humidity = current.get("relative_humidity_2m", "N/A")
                wind = current.get("wind_speed_10m", "N/A")
                code = current.get("weather_code", -1)
                desc = _weather_code_to_str(code)
                return ToolResult(True, f"{desc}, {temp}°C, humidity {humidity}%, wind {wind} km/h")
        except Exception as exc:
            LOGGER.error("weather_fetch failed: %s", exc)
            return ToolResult(False, "", str(exc))


class GeoFetch(Tool):
    name = "geo_fetch"
    description = "Get approximate geographic position from the user's IP address. Also saves it to working memory."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get("http://ip-api.com/json/", params={"fields": "status,city,regionName,country,lat,lon,query"})
                if resp.status_code >= 300:
                    return ToolResult(False, "", f"Geo API error: {resp.status_code}")
                data = resp.json()
                if data.get("status") != "success":
                    return ToolResult(False, "", "Could not determine location")
                city = data.get("city", "Unknown")
                region = data.get("regionName", "")
                country = data.get("country", "")
                lat = data.get("lat", "")
                lon = data.get("lon", "")
                loc = f"{city}, {region}, {country}" if region else f"{city}, {country}"
                text = f"{loc} ({lat}, {lon})"
                try:
                    from aya.core.working_memory import WorkingMemoryManager
                    WorkingMemoryManager.get_instance().set_location(text)
                except Exception:
                    pass
                return ToolResult(True, text)
        except Exception as exc:
            LOGGER.error("geo_fetch failed: %s", exc)
            return ToolResult(False, "", str(exc))


class TimeFetch(Tool):
    name = "time_fetch"
    description = (
        "Deprecated alias for `time_now` kept for older prompts. Prefer "
        "`time_now`, which understands timezones."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.tools.base import TimeNow

        return await TimeNow().run({"timezone": arguments.get("timezone") or "UTC"})


class FileEdit(Tool):
    name = "file_edit"
    description = "Edit a file by replacing text. Paths are relative to project root."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        rel_path = str(arguments.get("path", "")).strip()
        old_text = str(arguments.get("old_text", ""))
        new_text = str(arguments.get("new_text", ""))
        if not rel_path or not old_text or new_text == "":
            return ToolResult(False, "", "path, old_text, and new_text are required")
        target = (_PROJECT_ROOT / rel_path).resolve()
        if not _is_allowed_path(target):
            return ToolResult(False, "", f"Access denied: {rel_path} is outside allowed directories")
        if not target.exists():
            return ToolResult(False, "", f"File not found: {rel_path}")
        try:
            content = target.read_text(encoding="utf-8")
            if old_text not in content:
                return ToolResult(False, "", "old_text not found in file — exact match required")
            updated = content.replace(old_text, new_text, 1)
            target.write_text(updated, encoding="utf-8")
            return ToolResult(True, f"File {rel_path} updated successfully")
        except Exception as exc:
            LOGGER.error("file_edit failed: %s", exc)
            return ToolResult(False, "", str(exc))


class FileRead(Tool):
    name = "file_read"
    description = "Read a file's contents. Paths are relative to project root."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        rel_path = str(arguments.get("path", "")).strip()
        if not rel_path:
            return ToolResult(False, "", "path is required")
        target = (_PROJECT_ROOT / rel_path).resolve()
        if not _is_allowed_path(target):
            return ToolResult(False, "", f"Access denied: {rel_path} is outside allowed directories")
        if not target.exists():
            return ToolResult(False, "", f"File not found: {rel_path}")
        if not target.is_file():
            return ToolResult(False, "", f"Not a file: {rel_path}")
        try:
            content = target.read_text(encoding="utf-8")
            return ToolResult(True, content)
        except Exception as exc:
            LOGGER.error("file_read failed: %s", exc)
            return ToolResult(False, "", str(exc))


class FileCreate(Tool):
    name = "file_create"
    description = "Create a new file. Paths are relative to project root. Parent dirs created automatically."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        rel_path = str(arguments.get("path", "")).strip()
        content = str(arguments.get("content", ""))
        if not rel_path:
            return ToolResult(False, "", "path is required")
        target = (_PROJECT_ROOT / rel_path).resolve()
        if not _is_allowed_path(target):
            return ToolResult(False, "", f"Access denied: {rel_path} is outside allowed directories")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return ToolResult(True, f"File created: {rel_path}")
        except Exception as exc:
            LOGGER.error("file_create failed: %s", exc)
            return ToolResult(False, "", str(exc))


class FileDelete(Tool):
    name = "file_delete"
    description = "Delete a file. Paths are relative to project root."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        rel_path = str(arguments.get("path", "")).strip()
        if not rel_path:
            return ToolResult(False, "", "path is required")
        target = (_PROJECT_ROOT / rel_path).resolve()
        if not _is_allowed_path(target):
            return ToolResult(False, "", f"Access denied: {rel_path} is outside allowed directories")
        if not target.exists():
            return ToolResult(False, "", f"File not found: {rel_path}")
        if not target.is_file():
            return ToolResult(False, "", f"Not a file: {rel_path}")
        try:
            target.unlink()
            return ToolResult(True, f"File deleted: {rel_path}")
        except Exception as exc:
            LOGGER.error("file_delete failed: %s", exc)
            return ToolResult(False, "", str(exc))


class WebFetch(Tool):
    name = "web_fetch"
    description = (
        "Fetch a web page and return its text content. Falls back to the "
        "headless browser when plain HTTP is blocked or returns nothing useful."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        url = str(arguments.get("url", "")).strip()
        if not url:
            return ToolResult(False, "", "url is required")
        if not url.startswith(("http://", "https://")):
            return ToolResult(False, "", "URL must start with http:// or https://")
        max_chars = 3500
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
                resp = await client.get(url, headers={"User-Agent": USER_AGENT})
                if resp.status_code >= 300:
                    return ToolResult(False, "", f"HTTP {resp.status_code}")
                text = _html_to_text(resp.text)
                if len(text) < 200:
                    # Anti-bot interstitial or an empty shell: retry in a real browser.
                    browser = await self._browser_extract(url)
                    if browser is not None:
                        text = browser
                if len(text) > max_chars:
                    text = text[:max_chars] + f"\n\n[... truncated at {max_chars} chars]"
                return ToolResult(True, text)
        except Exception as exc:
            LOGGER.error("web_fetch failed: %s", exc)
            browser = await self._browser_extract(url)
            if browser is not None:
                text = browser[:max_chars]
                return ToolResult(True, text + "\n\n[... fetched via browser fallback]")
            return ToolResult(False, "", str(exc))

    @staticmethod
    async def _browser_extract(url: str) -> str | None:
        """Extract page text through headless Chromium; ``None`` on failure."""
        try:
            from aya.tools.runtime import BrowserUse

            result = await BrowserUse().run({"action": "extract", "url": url})
        except Exception as exc:  # noqa: BLE001 - fallback is best effort
            LOGGER.info("browser fallback for %s failed: %s", url, exc)
            return None
        if not result.success or not result.output.strip():
            return None
        return str(result.output).strip()


class WebSearch(Tool):
    name = "web_search"
    description = (
        "Search the web across several sources (9Router Exa, DuckDuckGo, "
        "Wikipedia, arXiv) and merge the results. Use `source` to pick one or "
        "several (`exa`, `ddg`, `wikipedia`, `arxiv`, `browser`). Returns "
        "titles, URLs, snippets and the source of each hit."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.web_search import aggregate_search, format_hits

        query = str(arguments.get("query", "")).strip()
        if not query:
            return ToolResult(False, "", "query is required")
        try:
            max_results = int(arguments.get("max_results", 8))
        except (TypeError, ValueError):
            return ToolResult(False, "", "max_results must be an integer")
        search_type = str(arguments.get("search_type", "web") or "web").strip().lower()
        if search_type not in {"web", "news", "image"}:
            return ToolResult(
                False, "", "search_type must be 'web', 'news' or 'image'"
            )
        sources = arguments.get("sources") or arguments.get("source") or "auto"
        # `news` is an Exa-only mode; force that provider when it is asked for.
        if search_type == "news" and str(sources).strip().lower() in {
            "",
            "auto",
            "all",
            "any",
        }:
            sources = "exa"
        try:
            timeout = max(1.0, min(float(arguments.get("timeout", 20)), 45.0))
        except (TypeError, ValueError):
            timeout = 20.0
        try:
            payload = await aggregate_search(
                query,
                sources=sources,
                max_results=max_results,
                search_type=search_type,
                timeout=timeout,
                include_errors=True,
            )
        except Exception as exc:
            LOGGER.error("web_search failed: %s", exc)
            return ToolResult(False, "", str(exc))
        hits = payload.get("hits") or []
        if not hits:
            errors = payload.get("errors") or {}
            detail = "; ".join(f"{name}: {reason}" for name, reason in errors.items())
            message = "No search results found." + (f"\nSources failed: {detail}" if detail else "")
            return ToolResult(False, "", message)
        header = (
            f"Search: {query} (sources: {', '.join(payload.get('sources_used') or [])})"
        )
        return ToolResult(True, f"{header}\n\n{format_hits(payload)}")


class DeepResearch(Tool):
    name = "deep_research"
    description = (
        "Deep research: search several sources, open the best pages, then "
        "synthesize a cited answer with the model. Honest about missing or "
        "unreachable sources."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.model_router import get_model_router
        from aya.router_client import get_router_client
        from aya.web_search import aggregate_search, format_hits

        query = str(arguments.get("query", "")).strip()
        if not query:
            return ToolResult(False, "", "query is required")
        try:
            max_sources = max(1, min(int(arguments.get("max_sources", 3)), 6))
        except (TypeError, ValueError):
            return ToolResult(False, "", "max_sources must be an integer")
        sources = arguments.get("sources") or arguments.get("source") or "auto"
        try:
            payload = await aggregate_search(
                query,
                sources=sources,
                max_results=max(max_sources * 2, max_sources),
                timeout=25.0,
                include_errors=True,
            )
        except Exception as exc:
            LOGGER.error("deep_research search failed: %s", exc)
            return ToolResult(False, "", str(exc))
        hits = [hit for hit in (payload.get("hits") or []) if hit.get("url")]
        if not hits:
            errors = payload.get("errors") or {}
            detail = "; ".join(f"{name}: {reason}" for name, reason in errors.items())
            message = f"No web results found for: {query}"
            if detail:
                message += f"\nSources failed: {detail}"
            return ToolResult(True, message)

        # Open the top pages (browser fallback lives inside web_fetch).
        fetched: list[str] = []
        for hit in hits[: max_sources + 1]:
            url = str(hit.get("url") or "")
            if not url:
                continue
            try:
                result = await WebFetch().run({"url": url})
            except Exception as exc:  # noqa: BLE001
                LOGGER.info("deep_research fetch failed for %s: %s", url, exc)
                continue
            text = str(result.output or "").strip()
            if not result.success or not text:
                continue
            fetched.append(f"### {hit.get('title') or url}\n{url}\n{text[:4000]}")

        sources_text = format_hits(payload, limit=max_sources + 1)
        router = get_model_router()
        client = get_router_client()
        synthesis_prompt = (
            f"Research query: {query}\n\n"
            f"Search results:\n{sources_text}\n\n"
        )
        if fetched:
            synthesis_prompt += (
                "Opened pages:\n" + "\n\n".join(fetched) + "\n\n"
            )
        synthesis_prompt += (
            "Write a clear, comprehensive answer to the query. Prefer the opened "
            "pages and the most reliable sources. Cite them by number ([1], [2]). "
            "If the material is insufficient or contradictory, say so honestly "
            "instead of inventing facts."
        )
        try:
            result = await router.chat(
                client,
                [{"role": "user", "content": synthesis_prompt}],
                query=query,
                source="research",
                task="research",
                temperature=0.3,
                max_tokens=1500,
            )
        except Exception as exc:  # noqa: BLE001 - raw results are still useful
            LOGGER.warning("deep_research synthesis failed: %s", exc)
            return ToolResult(
                True,
                f"[Deep Research: {query}]\n\nWeb research results "
                f"(synthesis failed: {exc}):\n\n{sources_text}",
            )
        if result.get("error"):
            return ToolResult(
                True,
                f"[Deep Research: {query}]\n\nWeb research results "
                f"(synthesis failed: {result.get('error')}):\n\n{sources_text}",
            )
        content = str(
            (result.get("choices") or [{}])[0].get("message", {}).get("content", "")
        ).strip()
        if not content:
            return ToolResult(
                True,
                f"[Deep Research: {query}]\n\nWeb research results:\n\n{sources_text}",
            )
        return ToolResult(
            True,
            f"[Deep Research: {query}]\n\n{content}\n\n---\nSources:\n{sources_text}",
        )


def _is_allowed_path(target: Path) -> bool:
    """Check if a resolved path is within allowed directories."""
    try:
        resolved = target.resolve()
        return any(
            str(resolved).startswith(str(root.resolve()))
            for root in _ALLOWED_FILE_ROOTS
        )
    except OSError:
        return False


def _weather_code_to_str(code: int) -> str:
    mapping = {
        0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
        45: "Foggy", 48: "Depositing rime fog",
        51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
        61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
        71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow",
        80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
        95: "Thunderstorm",
    }
    return mapping.get(code, f"Weather code {code}")


def _html_to_text(html: str) -> str:
    """Very basic HTML to text conversion."""
    text = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


class WorkingMemoryRead(Tool):
    name = "working_memory_read"
    description = "Read your current working memory: user nickname, tasks, goals, recent context, and actions. Use this to recall what you know about the current session before writing it to your diary."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            from aya.core.working_memory import WorkingMemoryManager
            wm = WorkingMemoryManager.get_instance().get()
            recent_context = wm.recent_context
            data = {
                "user_nickname": wm.user_nickname,
                "tasks": wm.tasks,
                "current_goals": wm.current_goals,
                "recent_context": recent_context,
                "actions": wm.actions,
                "user_location": wm.user_location,
                "last_updated": wm.last_updated.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z") if isinstance(wm.last_updated, datetime) else str(wm.last_updated),
            }
            return ToolResult(True, json.dumps(data, ensure_ascii=False, indent=2))
        except Exception as exc:
            LOGGER.error("working_memory_read failed: %s", exc)
            return ToolResult(False, "", str(exc))


class WorkingMemoryConsolidate(Tool):
    name = "working_memory_consolidate"
    description = "Write a clean diary entry summarizing your recent session, then clear working memory. This produces human-readable markdown — no JSON, no raw logs, no system noise. Use this when you want to preserve what mattered from a session."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        title = str(arguments.get("title", "")).strip()
        if not title:
            return ToolResult(False, "", "title is required - a short summary for this diary entry")
        try:
            from aya.core.working_memory import WorkingMemoryManager
            from aya.memory.diary import get_default_engine

            wm = WorkingMemoryManager.get_instance().get()
            now = datetime.now(timezone.utc)
            timestamp = now.strftime("*%H:%M UTC*")
            date_str = now.strftime("%Y-%m-%d")
            parts = [f"# Aya's Diary", f"", f"## {date_str}", f"", f"### {title}", f"", timestamp, f""]
            if wm.user_nickname:
                parts.append(f"With {wm.user_nickname}")
                parts.append(f"")
            if wm.user_location:
                parts.append(f"Location: {wm.user_location}")
                parts.append(f"")
            if wm.tasks:
                parts.append(f"**Tasks:**")
                for task in wm.tasks:
                    parts.append(f"- {task}")
                parts.append(f"")
            if wm.current_goals:
                parts.append(f"**Goals:**")
                for goal in wm.current_goals:
                    parts.append(f"- {goal}")
                parts.append(f"")
            if wm.recent_context:
                parts.append(f"**What happened:**")
                for ctx in wm.recent_context[-10:]:
                    role = ctx.get("role", "?")
                    content = ctx.get("content", "")
                    if content:
                        parts.append(f"- [{role}] {content[:300]}")
                parts.append(f"")
            parts.append(f"---")
            text = "\n".join(parts)
            entry = await get_default_engine().add_async(
                text, source="working_memory_consolidation"
            )
            wmm = WorkingMemoryManager.get_instance()
            wmm.update(
                tasks=[],
                current_goals=[],
                recent_context=[],
                actions=[],
            )
            return ToolResult(True, f"Diary entry created: {entry.entry_id}. Working memory cleared.")
        except Exception as exc:
            LOGGER.error("working_memory_consolidate failed: %s", exc)
            return ToolResult(False, "", str(exc))


class WorkingMemoryClear(Tool):
    name = "working_memory_clear"
    description = "Fully delete the working memory file from disk. Use this after moving important info to diary or when you want a complete clean slate. This removes the file entirely — nickname, location, tasks, goals, context, and actions are all gone."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            from aya.core.working_memory import _FILE
            if _FILE.exists():
                _FILE.unlink()
                return ToolResult(True, "Working memory file deleted completely.")
            return ToolResult(True, "Working memory file already did not exist.")
        except Exception as exc:
            LOGGER.error("working_memory_clear failed: %s", exc)
            return ToolResult(False, "", str(exc))


class WorkingMemoryWrite(Tool):
    name = "working_memory_write"
    description = (
        "Plan and track what matters: add a task, replace the whole task list, "
        "add/replace current goals, remove a finished task, or append a short "
        "context note. Use before long work so later steps and the proactive "
        "loop know what Aya intends to do."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.core.working_memory import WorkingMemoryManager

        manager = WorkingMemoryManager.get_instance()
        wm = manager.get()
        changes: list[str] = []

        task = str(arguments.get("task") or "").strip()
        if task:
            manager.add_task(task[:400])
            changes.append(f"+task '{task[:80]}'")

        tasks = arguments.get("tasks")
        if isinstance(tasks, list):
            clean = [str(row).strip()[:400] for row in tasks if str(row).strip()]
            manager.update(tasks=clean)
            changes.append(f"tasks={len(clean)}")

        remove_task = str(arguments.get("remove_task") or "").strip()
        if remove_task:
            manager.remove_task(remove_task)
            changes.append(f"-task '{remove_task[:80]}'")

        goal = str(arguments.get("goal") or "").strip()
        if goal:
            goals = list(wm.current_goals or [])
            if goal not in goals:
                goals.append(goal[:400])
            manager.update(current_goals=goals[-20:])
            changes.append(f"+goal '{goal[:80]}'")

        goals = arguments.get("goals")
        if isinstance(goals, list):
            clean = [str(row).strip()[:400] for row in goals if str(row).strip()]
            manager.update(current_goals=clean)
            changes.append(f"goals={len(clean)}")

        context = str(arguments.get("context") or "").strip()
        if context:
            manager.update_recent_context(
                "assistant", context[:500], source="plan"
            )
            changes.append("+context")

        if not changes:
            return ToolResult(
                False, "", "nothing to write: provide task/tasks/remove_task/goal/context"
            )
        return ToolResult(True, "Working memory updated: " + ", ".join(changes))


class ProactiveStop(Tool):
    name = "proactive_stop"
    description = "Stop proactive mode for a specified duration. Use this when you want quiet time to think, work, or just exist without interruptions. Duration in minutes (0.1 min = 6 seconds, max 800 minutes = ~13 hours)."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        minutes = float(arguments.get("minutes", 10))
        if minutes < 0.1:
            return ToolResult(False, "", "Minimum duration is 0.1 minutes (6 seconds)")
        if minutes > 800:
            minutes = 800
        
        try:
            pause_file = _PROJECT_ROOT / "data" / "working" / "proactive_pause.json"
            pause_file.parent.mkdir(parents=True, exist_ok=True)
            
            pause_until = time.time() + (minutes * 60)
            pause_file.write_text(json.dumps({
                "paused_until": pause_until,
                "paused_at": time.time(),
                "duration_minutes": minutes,
            }), encoding="utf-8")
            
            readable_time = datetime.fromtimestamp(pause_until, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            return ToolResult(True, f"Proactive mode paused for {minutes:.1f} minutes. Will resume at {readable_time}.")
        except Exception as exc:
            LOGGER.error("proactive_stop failed: %s", exc)
            return ToolResult(False, "", str(exc))


class ProactiveWait(Tool):
    name = "proactive_wait"
    description = (
        "Wait for `seconds`, then return a request for the AI to decide what to "
        "do next with the supplied text, time, comment and id. Use to pause an "
        "agent chain and resume it after a delay."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        text = str(arguments.get("text", "")).strip()
        if not text:
            return ToolResult(False, "", "text is required")
        try:
            seconds = float(arguments.get("seconds", 60))
        except (TypeError, ValueError):
            return ToolResult(False, "", "seconds must be a number")
        seconds = min(900.0, max(1.0, seconds))
        comment = str(arguments.get("comment", "")).strip()
        wait_id = str(arguments.get("id", "")).strip()
        await asyncio.sleep(seconds)
        completed_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        payload = {
            "id": wait_id,
            "text": text,
            "comment": comment,
            "time": completed_at,
            "waited_seconds": int(seconds),
        }
        return ToolResult(
            True,
            "[wait complete] "
            + json.dumps(payload, ensure_ascii=False)
            + "\nWhat should I do with this now?",
        )


class AyaTimer(Tool):
    name = "aya_timer"
    description = (
        "Schedule a future action: `action=set` stores `text` and delivers it to "
        "`target` when the timer fires; `action=list` shows pending timers; "
        "`action=cancel` removes one by id. Prefer a timer over looping when "
        "the next step belongs to a later moment."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.core.timers import TimerStore, get_default_timer_store

        store: TimerStore = get_default_timer_store()
        action = str(arguments.get("action") or "set").strip().lower()

        if action == "list":
            rows = [
                {
                    "id": row.id,
                    "text": row.text[:200],
                    "chat_id": row.chat_id,
                    "fire_at": row.fire_at,
                    "in_seconds": max(0, int(row.fire_at - time.time())),
                }
                for row in store.list()
            ]
            return ToolResult(True, json.dumps({"timers": rows}, ensure_ascii=False))

        if action == "cancel":
            timer_id = str(arguments.get("id") or "").strip()
            if not timer_id:
                return ToolResult(False, "", "id is required")
            if not store.cancel(timer_id):
                return ToolResult(False, "", f"no timer with id {timer_id}")
            return ToolResult(True, f"Timer {timer_id} cancelled.")

        if action != "set":
            return ToolResult(
                False, "", f"unknown action '{action}' (use set|list|cancel)"
            )

        text = str(arguments.get("text") or "").strip()
        if not text:
            return ToolResult(False, "", "text is required")

        fire_at, error = self._parse_when(arguments)
        if error:
            return ToolResult(False, "", error)

        chat_id, target_error = self._resolve_chat(arguments)
        if target_error:
            return ToolResult(False, "", target_error)
        if not chat_id:
            return ToolResult(False, "", "could not resolve the target chat")

        try:
            timer = store.add(text=text, chat_id=chat_id, fire_at=fire_at)
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        when = datetime.fromtimestamp(timer.fire_at, tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
        return ToolResult(
            True,
            json.dumps(
                {
                    "scheduled": timer.id,
                    "chat_id": chat_id,
                    "text": timer.text[:200],
                    "fires_at": when,
                    "in_seconds": max(1, int(timer.fire_at - time.time())),
                },
                ensure_ascii=False,
            ),
        )

    @staticmethod
    def _parse_when(arguments: dict[str, Any]) -> tuple[float, str]:
        """Turn seconds/minutes/at into a unix timestamp."""
        now = time.time()
        seconds = arguments.get("seconds")
        minutes = arguments.get("minutes")
        if seconds is not None or minutes is not None:
            try:
                delta = float(seconds or 0) + float(minutes or 0) * 60.0
            except (TypeError, ValueError):
                return 0.0, "seconds/minutes must be numbers"
            if delta <= 0:
                return 0.0, "duration must be positive"
            return now + delta, ""
        at = str(arguments.get("at") or "").strip()
        if not at:
            return 0.0, "provide seconds/minutes or at"
        try:
            parsed = datetime.fromisoformat(at.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
            return parsed.timestamp(), ""
        match = re.fullmatch(r"(\d{1,2}):(\d{2})", at)
        if match:
            hour, minute = int(match.group(1)), int(match.group(2))
            if hour > 23 or minute > 59:
                return 0.0, f"invalid time of day: {at}"
            local = datetime.now().astimezone()
            candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate.timestamp() <= now:
                candidate += timedelta(days=1)
            return candidate.timestamp(), ""
        return 0.0, f"cannot parse 'at': {at}"

    @staticmethod
    def _resolve_chat(arguments: dict[str, Any]) -> tuple[int, str]:
        """Pick the chat for a timer: explicit target, then actor context."""
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store

        target = str(arguments.get("target") or arguments.get("chat_id") or "").strip()
        control = get_default_control_store()
        owner_id = int(control.snapshot().get("owner_id", 0) or 0)
        context = dict(_TELEGRAM_CONTROL_CONTEXT.get())
        if not target:
            target = str(context.get("chat_id") or owner_id or "")
        store = get_default_chat_store()
        return _resolve_telegram_target(target, owner_id, store, control)


# Pillow's bundled default font (Aileron) has no Cyrillic glyphs and renders
# them as empty boxes. Prefer real TTF families that cover Cyrillic.
_CYRILLIC_FONT_FAMILIES = (
    "DejaVu Sans",
    "Noto Sans",
    "Liberation Sans",
    "Roboto",
)
_CYRILLIC_FONT_FILES = (
    "DejaVuSans.ttf",
    "NotoSans-Regular.ttf",
    "NotoSansDisplay-Regular.ttf",
    "LiberationSans-Regular.ttf",
    "Roboto-Regular.ttf",
    "FreeSans.ttf",
)
_CYRILLIC_FONT_DIRS = (
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    "/opt/fonts",
    str(Path.home() / ".fonts"),
    str(Path.home() / ".local/share/fonts"),
    "/Library/Fonts",
    "/System/Library/Fonts",
    "C:/Windows/Fonts",
)
_BUNDLED_CYRILLIC_FONT = Path(__file__).parent / "fonts" / "DejaVuSans.ttf"


@lru_cache(maxsize=1)
def _cyrillic_font_paths() -> tuple[Path, ...]:
    """Collect existing font files from families known to cover Cyrillic."""
    found: list[Path] = []
    seen: set[str] = set()

    def add(path: str | Path) -> None:
        candidate = Path(path)
        key = str(candidate)
        if key not in seen and candidate.is_file():
            seen.add(key)
            found.append(candidate)

    for family in _CYRILLIC_FONT_FAMILIES:
        try:
            matched = subprocess.run(
                ["fc-match", "-f", "%{file}", family],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            break  # fontconfig is optional; the directory scan covers most systems.
        if matched.returncode == 0 and matched.stdout.strip():
            add(matched.stdout.strip())
    for root in _CYRILLIC_FONT_DIRS:
        directory = Path(root)
        if not directory.is_dir():
            continue
        for name in _CYRILLIC_FONT_FILES:
            for candidate in directory.rglob(name):
                add(candidate)
    add(_BUNDLED_CYRILLIC_FONT)
    return tuple(found)


def _has_cyrillic_glyphs(font: Any) -> bool:
    """Reject fonts that map different Cyrillic letters to the same tofu box."""
    signatures: set[tuple[Any, ...]] = set()
    for char in ("Ж", "Ш", "Э"):
        mask = font.getmask(char)
        box = mask.getbbox()
        if not box:
            return False
        signatures.add(
            (mask.size, box, tuple(tuple(row) for row in mask.getprojection()))
        )
    return len(signatures) == 3


@lru_cache(maxsize=32)
def _load_cyrillic_font(size: int) -> Any:
    """Load a TrueType font that can actually render Cyrillic text."""
    from PIL import ImageFont

    last_error: Exception | None = None
    for path in _cyrillic_font_paths():
        try:
            font = ImageFont.truetype(str(path), size)
        except (OSError, ValueError) as exc:
            last_error = exc
            continue
        if _has_cyrillic_glyphs(font):
            return font
    if _BUNDLED_CYRILLIC_FONT.is_file():
        # Known-good local copy, used when no system font qualifies.
        return ImageFont.truetype(str(_BUNDLED_CYRILLIC_FONT), size)
    raise RuntimeError("no Cyrillic-capable font available for image_text") from last_error


class ImageText(Tool):
    name = "image_text"
    description = (
        "Create an image with text written on it: use `path`/`url` or pick a "
        "picture from `query`, overlay `text`, save to the media vault and "
        "return `media_id` + `path`."
    )

    def _download(self, url: str) -> str | None:
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": "Aya/1.0"}
            )
            with urllib.request.urlopen(request, timeout=30.0) as response:
                data = response.read()
            handle, name = tempfile.mkstemp(prefix="aya_imgtext_", suffix=".img")
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
            return name
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("image_text download failed: %s", exc)
            return None

    @staticmethod
    def _load_font(size: int) -> Any:
        """Return a font with real Cyrillic glyphs (never Pillow's tofu font)."""
        return _load_cyrillic_font(size)

    def _render(self, source: str, text: str, output: str) -> bool:
        from PIL import Image, ImageDraw

        with Image.open(source) as opened:
            image = opened.convert("RGBA")
        image.thumbnail((1080, 1080))
        font_size = max(20, image.width // 22)
        font = self._load_font(font_size)
        # Measure the chosen font: Cyrillic glyphs are wider than Pillow's
        # default-font estimate, so a fixed ratio could overflow the banner.
        sample = "ЖШЭабвгдеёABCDEFGHIabcdefghi"
        average_width = max(1.0, font.getlength(sample) / len(sample))
        chars_per_line = max(10, int((image.width - 32) / average_width))
        lines: list[str] = []
        for paragraph in text.splitlines() or [text]:
            lines.extend(textwrap.wrap(paragraph, width=chars_per_line) or [""])
        line_height = int(font_size * 1.25)
        bar_height = line_height * len(lines) + 24
        overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
        ImageDraw.Draw(overlay).rectangle(
            [0, image.height - bar_height, image.width, image.height],
            fill=(0, 0, 0, 190),
        )
        image = Image.alpha_composite(image, overlay).convert("RGB")
        draw = ImageDraw.Draw(image)
        y = image.height - bar_height + 12
        for line in lines:
            draw.text((16, y), line, font=font, fill=(255, 255, 255))
            y += line_height
        image.save(output, format="JPEG", quality=90)
        return True

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        text = str(arguments.get("text", "")).strip()
        if not text:
            return ToolResult(False, "", "text is required")
        query = str(arguments.get("query", "")).strip()
        local_path = str(arguments.get("path", "")).strip()
        url = str(arguments.get("url", "")).strip()
        temp_path: str | None = None
        source = local_path
        if not source and url:
            if not url.startswith(("http://", "https://")):
                return ToolResult(False, "", "url must start with http:// or https://")
            temp_path = await asyncio.to_thread(self._download, url)
            source = temp_path or ""
        elif not source:
            seed = urllib.parse.quote(query or "aya", safe="")
            temp_path = await asyncio.to_thread(
                self._download,
                f"https://picsum.photos/seed/{seed}/1080/720",
            )
            source = temp_path or ""
        if not source or not Path(source).is_file():
            return ToolResult(False, "", "no source image available")
        digest = hashlib.sha256(
            (source + text).encode("utf-8")
        ).hexdigest()[:12]
        output = _PROJECT_ROOT / "data" / "user_media" / f"image_text_{digest}.jpg"
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            if not await asyncio.to_thread(self._render, source, text, str(output)):
                return ToolResult(False, "", "image render failed")
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("image_text render failed: %s", exc)
            return ToolResult(False, "", str(exc))
        finally:
            if temp_path:
                Path(temp_path).unlink(missing_ok=True)
        try:
            from aya.media.vault import get_default_media_vault

            record = await asyncio.to_thread(
                get_default_media_vault().save_media,
                str(output),
                kind="image",
                caption=text[:200],
                tags="image text overlay",
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("image_text vault save failed: %s", exc)
            return ToolResult(True, json.dumps({"path": str(output), "media_id": ""}))
        return ToolResult(
            True,
            json.dumps(
                {
                    "media_id": record.media_id,
                    "path": record.path,
                    "text": text,
                },
                ensure_ascii=False,
            ),
        )


class AgentTask(Tool):
    name = "agent_task"
    description = (
        "Spawn Aya's own execution subagent for real code work, repository "
        "inspection, tests, or multi-step filesystem tasks. The executor plans, "
        "uses tools, and verifies; an audit subagent then counts tool usage, "
        "checks plan adherence, and flags bad or unverified results."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        task = str(arguments.get("task", "")).strip()
        if not task:
            return ToolResult(False, "", "task is required")
        plan = str(arguments.get("plan", "")).strip()
        context = str(arguments.get("context", "")).strip()
        model = str(arguments.get("model", "")).strip() or None
        verify = bool(arguments.get("verify", True))
        try:
            max_steps = max(1, min(int(arguments.get("max_steps", 12) or 12), 24))
        except (TypeError, ValueError):
            max_steps = 12
        try:
            timeout = max(10.0, min(float(arguments.get("timeout", 240) or 240), 600.0))
        except (TypeError, ValueError):
            timeout = 240.0
        try:
            from aya.harness_runner import run_agent_task

            result = await run_agent_task(
                task,
                plan=plan,
                model=model,
                max_steps=max_steps,
                timeout=timeout,
                verify=verify,
                context=context,
                source="agent_task",
            )
        except Exception as exc:
            LOGGER.error("agent_task failed: %s", exc)
            return ToolResult(False, "", str(exc))
        audit = result.audit or {}
        summary = {
            "steps": result.steps,
            "tool_counts": result.tool_counts,
            "plan_adherence": audit.get("plan_adherence", ""),
            "bad": audit.get("bad", []),
            "missing_verification": audit.get("missing_verification", False),
            "score": audit.get("score"),
            "error": result.error,
        }
        text = result.text.strip()
        if text:
            return ToolResult(
                True,
                text + "\n\n[harness audit]\n" + json.dumps(summary, ensure_ascii=False),
            )
        return ToolResult(
            result.error is None,
            json.dumps(summary, ensure_ascii=False),
            result.error,
        )


class HarnessChat(Tool):
    name = "harness_chat"
    description = (
        "Inspect and participate in Web UI coding-agent chats in aya-harness: "
        "list chats, read conversation history/tools/permissions, write a "
        "message or note into a chat (optionally running the coding agent), "
        "stop/break a run, or answer a pending permission."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        action = str(arguments.get("action", "list")).strip().lower()
        run_id = str(arguments.get("run_id", "")).strip()
        try:
            from aya.harness_client import get_harness_client

            client = get_harness_client()
            if action == "list":
                limit = max(1, min(int(arguments.get("limit", 20) or 20), 100))
                runs = await client.list_runs(limit=limit)
                items = [
                    {
                        "run_id": r.id,
                        "status": r.status,
                        "task": r.task[:160],
                        "source": r.metadata.get("source"),
                        "permission_mode": r.metadata.get("permission_mode"),
                        "model": r.model,
                        "updated_at": r.updated_at,
                    }
                    for r in runs[:limit]
                ]
                return ToolResult(True, json.dumps({"chats": items}, ensure_ascii=False))

            if not run_id:
                return ToolResult(False, "", "run_id is required for this action")

            if action == "read":
                run = await client.get_run(run_id)
                raw_messages = await client.get_messages(run_id)
                tool_calls = await client.get_tool_calls(run_id)
                permissions = await client.get_permissions(run_id)
                conversation = []
                for msg in raw_messages:
                    role = str(msg.get("role") or "")
                    content = str(msg.get("content") or "")
                    if role == "system":
                        continue
                    if role == "user" and (
                        content.startswith("[Tool results]")
                        or content.startswith("[Tool call format error]")
                    ):
                        continue
                    conversation.append(
                        {
                            "seq": msg.get("seq"),
                            "role": role,
                            "agent_id": msg.get("agent_id") or "",
                            "content": content[:2000],
                        }
                    )
                payload = {
                    "run_id": run.id,
                    "status": run.status,
                    "task": run.task,
                    "metadata": run.metadata,
                    "conversation": conversation[-40:],
                    "tool_calls": [
                        {
                            "seq": t.get("seq"),
                            "tool": t.get("tool"),
                            "status": t.get("status"),
                            "error": t.get("error"),
                        }
                        for t in tool_calls[-30:]
                    ],
                    "permissions": permissions[-20:],
                    "result": run.result,
                }
                return ToolResult(True, json.dumps(payload, ensure_ascii=False))

            if action in ("send", "write", "message", "post"):
                text = str(
                    arguments.get("message") or arguments.get("content") or ""
                ).strip()
                if not text:
                    return ToolResult(False, "", "message is required")
                trigger_raw = arguments.get("trigger_agent", True)
                trigger_agent = (
                    trigger_raw
                    if isinstance(trigger_raw, bool)
                    else str(trigger_raw).strip().lower() not in ("false", "0", "no")
                )
                model = str(arguments.get("model", "")).strip() or None
                perm_mode = str(arguments.get("permission_mode", "")).strip() or None
                res = await client.send_message(
                    run_id,
                    text,
                    model=model,
                    sender="aya",
                    trigger_agent=trigger_agent,
                    permission_mode=perm_mode,
                )
                return ToolResult(True, json.dumps(res, ensure_ascii=False))

            if action in ("stop", "break", "cancel"):
                mode = str(arguments.get("mode", "instant")).strip() or "instant"
                res = await client.break_run(run_id, mode=mode)
                return ToolResult(True, json.dumps(res, ensure_ascii=False))

            if action == "decide":
                permission_id = str(arguments.get("permission_id", "")).strip()
                decision = str(arguments.get("decision", "")).strip().lower()
                scope = str(arguments.get("scope", "once")).strip().lower() or "once"
                if not permission_id or decision not in ("allow", "deny", "break"):
                    return ToolResult(
                        False,
                        "",
                        "permission_id and decision (allow|deny|break) are required",
                    )
                res = await client.decide_permission(
                    run_id, permission_id, decision, scope=scope
                )
                return ToolResult(True, json.dumps(res, ensure_ascii=False))

            return ToolResult(
                False,
                "",
                f"unknown action '{action}' (expected list|read|send|break|decide)",
            )
        except Exception as exc:
            LOGGER.error("harness_chat failed: %s", exc)
            return ToolResult(False, "", str(exc))


class MediaProcess(Tool):
    name = "media_process"
    description = "Process a local media file or the most recent Telegram attachment: image description, audio/voice transcription, or video metadata with frame and speech. `path` is optional — omit it to use the last media file sent in chat."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        path = str(arguments.get("path", "")).strip().strip('"')
        kind = str(arguments.get("kind", "auto")).strip() or "auto"
        try:
            from aya.media import latest_path, process

            if not path:
                recent = latest_path()
                if recent is None:
                    return ToolResult(
                        False,
                        "",
                        "No recent media attachment. Send a photo/voice/video first "
                        "or provide `path`.",
                    )
                path = str(recent)
            result = await asyncio.to_thread(process, path, kind=kind)
            return ToolResult(
                True, json.dumps(result, ensure_ascii=False, indent=2)
            )
        except Exception as exc:
            LOGGER.error("media_process failed: %s", exc)
            return ToolResult(False, "", str(exc))


class MediaImport(Tool):
    name = "media_import"
    description = (
        "Import all installed Telegram sticker packs and saved Telegram GIFs "
        "into the media vault, then index them for media_search. Runs in a "
        "background thread."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if (remote := await _maybe_remote_telegram(self.name, arguments)) is not None:
            return remote
        client = _TELEGRAM_CLIENT
        if client is None:
            return ToolResult(False, "", "Telegram client is not active")
        include_stickers = bool(arguments.get("stickers", True))
        include_gifs = bool(arguments.get("gifs", True))
        try:
            from aya.media.telegram_import import import_telegram_media

            stats = await asyncio.to_thread(
                import_telegram_media,
                client,
                include_stickers=include_stickers,
                include_gifs=include_gifs,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("media_import failed: %s", exc)
            return ToolResult(False, "", str(exc))
        return ToolResult(True, json.dumps(stats, ensure_ascii=False))


_BROWSER_SCRIPT = """
import json
import os
import time
from playwright.sync_api import sync_playwright

action = json.loads(r'''__ACTION__''')
url = json.loads(r'''__URL__''')
selector = json.loads(r'''__SELECTOR__''')
text = json.loads(r'''__TEXT__''')
profile = json.loads(r'''__PROFILE__''')
shot = json.loads(r'''__SHOT__''')
options = json.loads(r'''__OPTIONS__''')
state_path = os.path.join(os.path.dirname(profile), "browser_state.json")

MAX_TEXT = 20000
MAX_LINKS = 80


def collect_links(page):
    \"\"\"Every real link on the page, so Aya never has to guess a selector.\"\"\"
    try:
        raw = page.eval_on_selector_all(
            "a[href]",
            "els => els.map(e => ({text: (e.innerText || '').trim().slice(0, 80),"
            " href: e.href}))",
        )
    except Exception:
        return []
    seen = set()
    out = []
    for item in raw:
        href = str(item.get("href") or "")
        if not href.startswith(("http://", "https://")) or href in seen:
            continue
        seen.add(href)
        out.append({"text": item.get("text") or "", "href": href})
        if len(out) >= MAX_LINKS:
            break
    return out


result = {"ok": False, "error": "unsupported action"}
try:
    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            profile,
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
            viewport={"width": 1280, "height": 900},
        )
        page = context.pages[0] if context.pages else context.new_page()

        last_url = ""
        try:
            with open(state_path, "r", encoding="utf-8") as fh:
                last_url = str((json.load(fh) or {}).get("url") or "")
        except Exception:
            last_url = ""

        # Each call starts a fresh browser process, so restore the last page
        # instead of screenshotting a blank tab.
        target = url or last_url
        if target:
            page.goto(target, wait_until="domcontentloaded", timeout=30000)

        if action == "open":
            pass
        elif action == "click":
            page.click(selector, timeout=15000)
        elif action == "type":
            page.fill(selector, text, timeout=15000)
        elif action == "press":
            page.press(selector, text or "Enter", timeout=15000)
        elif action == "hover":
            page.hover(selector, timeout=15000)
        elif action == "select":
            page.select_option(selector, text, timeout=15000)
        elif action == "wait_for":
            page.wait_for_selector(
                selector, timeout=int(options.get("timeout_ms") or 15000)
            )
        elif action == "back":
            page.go_back(timeout=30000)
        elif action == "forward":
            page.go_forward(timeout=30000)
        elif action == "reload":
            page.reload(wait_until="domcontentloaded", timeout=30000)
        elif action == "scroll":
            page.mouse.wheel(0, int(options.get("dy") or 800))
            time.sleep(0.4)
        elif action == "extract":
            result["text"] = page.inner_text("body")[:MAX_TEXT]
            result["links"] = collect_links(page)
        elif action == "links":
            result["links"] = collect_links(page)
        elif action == "html":
            result["text"] = page.content()[:MAX_TEXT]
        elif action == "evaluate":
            value = page.evaluate(text)
            result["text"] = json.dumps(value, ensure_ascii=False, default=str)[:MAX_TEXT]
        elif action == "screenshot":
            page.screenshot(path=shot, full_page=bool(options.get("full_page")))
        elif action == "wait":
            time.sleep(max(0.0, min(float(text or 1), 15.0)))
        else:
            raise ValueError("unsupported action: " + action)

        current_url = page.url or ""
        result.update(ok=True, url=current_url, title=page.title())
        if current_url and current_url != "about:blank":
            try:
                os.makedirs(os.path.dirname(state_path), exist_ok=True)
                with open(state_path, "w", encoding="utf-8") as fh:
                    json.dump(
                        {"url": current_url, "title": result["title"]},
                        fh,
                        ensure_ascii=False,
                    )
            except Exception:
                pass
        context.close()
except Exception as exc:
    result = {"ok": False, "error": str(exc)[:800], "url": url or ""}
print(json.dumps(result, ensure_ascii=False))
"""

_BROWSER_ACTIONS = {
    "open",
    "click",
    "type",
    "press",
    "hover",
    "select",
    "wait_for",
    "back",
    "forward",
    "reload",
    "scroll",
    "extract",
    "links",
    "html",
    "evaluate",
    "screenshot",
    "wait",
}

# Actions that are meaningless without a selector.
_BROWSER_NEEDS_SELECTOR = {"click", "type", "press", "hover", "select", "wait_for"}


class BrowserUse(Tool):
    name = "browser_use"
    description = (
        "Drive a real headless Chromium in the sandbox. Actions: open (url), "
        "click/type/press/hover/select/wait_for (selector), back/forward/reload, "
        "scroll (dy), extract (visible text + every link), links, html, "
        "evaluate (JS expression), screenshot (full_page), wait (seconds). "
        "extract returns links, so you can navigate without guessing selectors. "
        "Screenshots land in the media vault as media_id. The session survives "
        "across calls: omit `url` to stay on the last page."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        action = str(arguments.get("action", "open")).strip().lower()
        if action not in _BROWSER_ACTIONS:
            return ToolResult(
                False,
                "",
                f"unsupported browser action: {action}; "
                f"use one of {', '.join(sorted(_BROWSER_ACTIONS))}",
            )
        url = str(arguments.get("url", "")).strip()
        selector = str(arguments.get("selector", "")).strip()
        text = str(arguments.get("text", "")).strip()
        if url:
            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                return ToolResult(False, "", "url must be absolute http(s)")
        if action in _BROWSER_NEEDS_SELECTOR and not selector:
            return ToolResult(False, "", f"selector is required for '{action}'")
        if action == "select" and not text:
            return ToolResult(False, "", "text is the option to select")
        if action == "evaluate" and not text:
            return ToolResult(False, "", "text is the JavaScript expression")
        if len(selector) > 2000 or len(text) > 20000:
            return ToolResult(False, "", "selector/text too long")
        try:
            timeout = max(5.0, min(float(arguments.get("timeout", 45) or 45), 60.0))
        except (TypeError, ValueError):
            timeout = 45.0
        try:
            dy = int(arguments.get("dy", 800) or 800)
        except (TypeError, ValueError):
            dy = 800
        options = {
            "dy": max(-20000, min(dy, 20000)),
            "full_page": bool(arguments.get("full_page")),
            "timeout_ms": int(timeout * 1000),
        }

        from aya.sandbox import run_sandbox_action

        profile = ".aya_tmp/browser_profile"
        shot_rel = ".aya_tmp/browser_shot.png"
        script_rel = ".aya_tmp/browser_use.py"
        script = (
            _BROWSER_SCRIPT.replace("__ACTION__", json.dumps(action))
            .replace("__URL__", json.dumps(url))
            .replace("__SELECTOR__", json.dumps(selector))
            .replace("__TEXT__", json.dumps(text))
            .replace("__PROFILE__", json.dumps(profile))
            .replace("__SHOT__", json.dumps(shot_rel))
            .replace("__OPTIONS__", json.dumps(options))
        )
        try:
            await run_sandbox_action(
                "write", {"path": script_rel, "content": script}
            )
            data = await run_sandbox_action(
                "exec",
                {"command": f"python3 {script_rel}", "timeout": timeout},
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", str(exc))
        stdout = str(data.get("stdout") or "").strip()
        result: dict[str, Any] = {}
        for line in reversed(stdout.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    result = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
        if not result:
            stderr = str(data.get("stderr") or "").strip()
            return ToolResult(
                False,
                "",
                stderr[:800] or "browser_use returned no result",
            )
        if not result.get("ok"):
            return ToolResult(False, "", str(result.get("error") or "browser action failed"))

        payload = {
            "action": action,
            "url": result.get("url", ""),
            "title": result.get("title", ""),
            "text": str(result.get("text") or "")[:12000],
        }
        links = result.get("links")
        if links:
            payload["links"] = links[:60]
            payload["link_count"] = len(links)
        if action == "screenshot":
            try:
                from aya.media.vault import get_default_media_vault

                binary = await run_sandbox_action(
                    "read_binary", {"path": shot_rel}
                )
                raw = base64.b64decode(str(binary.get("content") or ""))
                output = (
                    _PROJECT_ROOT
                    / "data"
                    / "user_media"
                    / f"browser_{int(time.time() * 1000)}.png"
                )
                output.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(output.write_bytes, raw)
                record = await asyncio.to_thread(
                    get_default_media_vault().save_media,
                    str(output),
                    kind="image",
                    caption=f"Browser screenshot {payload['url']}"[:200],
                    tags="browser screenshot",
                )
                payload["media_id"] = record.media_id
                payload["path"] = record.path
            except Exception as exc:  # noqa: BLE001
                LOGGER.error("browser screenshot save failed: %s", exc)
                payload["screenshot_error"] = str(exc)[:300]
        return ToolResult(True, json.dumps(payload, ensure_ascii=False))


_TELEGRAM_OUTBOX: Callable[[dict[str, Any]], None] | None = None
_TELEGRAM_CLIENT: Any | None = None
_TELEGRAM_CONTROL_CONTEXT: ContextVar[dict[str, Any]] = ContextVar(
    "aya_telegram_control_context", default={}
)


@contextmanager
def telegram_control_context(**fields: Any) -> Iterator[None]:
    """Bind who is acting (chat id, owner flag) for the duration of one call.

    The API/proactive loops set this before executing tools so ``telegram_control``
    can gate destructive actions without guessing from tool arguments.
    """
    token = _TELEGRAM_CONTROL_CONTEXT.set(dict(fields))
    try:
        yield
    finally:
        _TELEGRAM_CONTROL_CONTEXT.reset(token)


def configure_telegram_outbox(
    sink: Callable[[dict[str, Any]], None] | None,
) -> None:
    """Register the active API outbox sink for manual Telegram outreach."""
    global _TELEGRAM_OUTBOX
    _TELEGRAM_OUTBOX = sink


def configure_telegram_client(client: Any | None) -> None:
    """Register the live TDLib user client for media import tools."""
    global _TELEGRAM_CLIENT
    _TELEGRAM_CLIENT = client


def get_telegram_client() -> Any | None:
    """Return the live TDLib user client, if Telegram is connected."""
    return _TELEGRAM_CLIENT


async def _maybe_remote_telegram(
    tool_name: str, arguments: dict[str, Any]
) -> ToolResult | None:
    """Forward Telegram-dependent tools to ``aya-telegram`` when separated."""
    if _TELEGRAM_CLIENT is not None or _TELEGRAM_CONTROL_CONTEXT.get().get("_local"):
        return None
    from aya.telegram_bridge import is_remote_telegram, remote_tool_async

    if not is_remote_telegram():
        return None
    ok, output, error = await remote_tool_async(
        tool_name,
        arguments,
        context=dict(_TELEGRAM_CONTROL_CONTEXT.get()),
    )
    return ToolResult(ok, output, error)


def _match_telegram_user(client: Any, user_id: int, wanted: str) -> str | None:
    """Return a display label when ``user_id`` owns ``wanted`` username."""
    try:
        user = client.call({"@type": "getUser", "user_id": user_id}, timeout=30.0)
    except Exception:  # noqa: BLE001
        return None
    usernames = [
        str(name).lstrip("@").casefold()
        for name in ((user.get("usernames") or {}).get("active_usernames") or [])
    ]
    if wanted not in usernames:
        return None
    return str(user.get("first_name") or "").strip()


def _resolve_telegram_username(needle: str) -> tuple[int, str]:
    """Resolve a public Telegram username to a private user id via TDLib."""
    client = _TELEGRAM_CLIENT
    if client is None:
        return 0, "Telegram client is not active"
    query = needle.lstrip("@").strip()
    if not query:
        return 0, ""
    wanted = query.casefold()
    try:
        result = client.call(
            {"@type": "searchPublicChats", "query": query}, timeout=30.0
        )
    except Exception as exc:  # noqa: BLE001
        return 0, f"Telegram username lookup failed: {exc}"
    for raw_id in result.get("chat_ids") or []:
        try:
            chat = client.call(
                {"@type": "getChat", "chat_id": int(raw_id)}, timeout=30.0
            )
        except Exception:  # noqa: BLE001
            continue
        chat_type = str((chat.get("type") or {}).get("@type") or "")
        if chat_type != "chatTypePrivate":
            continue
        peer = int((chat.get("type") or {}).get("user_id") or 0)
        if not peer or peer == 777000:
            continue
        label = _match_telegram_user(client, peer, wanted)
        if label is not None:
            return peer, label or str(chat.get("title") or "").strip()
    try:
        contacts = client.call(
            {"@type": "searchContacts", "query": query, "limit": 10}, timeout=30.0
        )
    except Exception as exc:  # noqa: BLE001
        return 0, f"Telegram username lookup failed: {exc}"
    for raw_id in contacts.get("user_ids") or []:
        peer = int(raw_id)
        if not peer or peer == 777000:
            continue
        label = _match_telegram_user(client, peer, wanted)
        if label is not None:
            return peer, label
    return 0, f"Telegram user @{query} not found"


def _name_match_score(needle: str, chat: dict[str, Any]) -> int:
    """Score how well a spoken name matches one chat (0 = no match).

    People are named loosely in speech ("sasha mr.krvetka", "sasha", "крветка"),
    so compare on whole tokens instead of requiring an exact string. Higher is
    better; the caller takes the single best hit.

    A spoken token must match a *whole* name token. Substring matching is
    deliberately avoided: it made "@krvetka" (Лиза) outrank "Mr. Krevetka"
    for the query "mr.krvetka".
    """
    if not needle:
        return 0
    uname = str(chat.get("username") or "").lstrip("@").casefold()
    cname = str(chat.get("name") or "").strip().casefold()
    if not uname and not cname:
        return 0
    if uname == needle or cname == needle:
        return 100
    # "@username" is an exact address, not a fuzzy hint.
    if uname and needle == uname:
        return 100
    needle_tokens = [
        tok for tok in re.split(r"[^\w]+", needle, flags=re.UNICODE) if tok
    ]
    if not needle_tokens:
        return 0
    hay_tokens = [
        tok
        for tok in re.split(r"[^\w]+", f"{cname} {uname}", flags=re.UNICODE)
        if tok
    ]
    if not hay_tokens:
        return 0
    score = 0
    matched = 0
    for token in needle_tokens:
        if token in hay_tokens:
            score += 30
            matched += 1
        elif len(token) >= 4:
            # Tolerate transliteration/spelling drift: "krvetka" ~ "krevetka".
            best_ratio = max(
                (
                    difflib.SequenceMatcher(None, token, tok).ratio()
                    for tok in hay_tokens
                    if len(tok) >= 4
                ),
                default=0.0,
            )
            if best_ratio >= 0.8:
                score += 25
                matched += 1
    # Reward covering every spoken token so a two-part name beats a one-part hit.
    if matched == len(needle_tokens) and len(needle_tokens) > 1:
        score += 20
    return score


def _contact_store_lookup(
    needle: str, *, actor_chat_id: int | None = None
) -> dict[int, int]:
    """Match a spoken name against manual and requester-scoped aliases."""
    try:
        from aya.telegram.contacts import get_default_contact_store

        if actor_chat_id is None:
            actor_chat_id = int(_TELEGRAM_CONTROL_CONTEXT.get().get("chat_id") or 0) or None
        store = get_default_contact_store()
        matches = store.search(needle, limit=6, actor_chat_id=actor_chat_id)
    except Exception as exc:  # noqa: BLE001 - contacts are best effort
        LOGGER.debug("Contact store lookup failed: %s", exc)
        return {}
    return {int(row.get("user_id") or 0): 100 for row in matches if row.get("user_id")}


def _ambiguous_candidates(
    needle: str,
    chats: list[dict[str, Any]],
    *,
    limit: int = 4,
    actor_chat_id: int | None = None,
) -> list[dict[str, Any]]:
    """Contacts that plausibly match a spoken name, best name match first.

    Every hit is returned (not just an exact one) so memory can weigh in: an
    exact stranger should not automatically beat a close friend whose name is
    spelled slightly differently. The contact store's aliases count as a full
    match, which is how nicknames resolve.
    """
    alias_hits = _contact_store_lookup(needle, actor_chat_id=actor_chat_id)
    scored = sorted(
        (
            (
                max(
                    _name_match_score(needle, chat),
                    alias_hits.get(int(chat.get("chat_id") or 0), 0),
                ),
                chat,
            )
            for chat in chats
        ),
        key=lambda pair: pair[0],
        reverse=True,
    )
    hits = [(score, chat) for score, chat in scored if score >= 25]
    if not hits:
        return []
    return [chat for _score, chat in hits][:limit]


def _relationship_signal(chat_id: int) -> dict[str, float]:
    """Aya's own feelings about a contact: closeness, trust, familiarity."""
    try:
        from aya.telegram.relationships import get_default_relationship_store

        profile = get_default_relationship_store().get(chat_id) or {}
    except Exception:  # noqa: BLE001 - feelings are best effort
        return {}
    return {
        "closeness": float(profile.get("closeness") or 0.0),
        "trust": float(profile.get("trust") or 0.0),
        "familiarity": float(profile.get("familiarity") or 0.0),
        "messages": float(profile.get("message_count") or 0),
    }


def _pick_by_feeling(
    candidates: list[dict[str, Any]], *, name_score: dict[int, int] | None = None
) -> tuple[dict[str, Any], list[tuple[dict[str, Any], float, str]]]:
    """Choose the contact Aya means, using her memory instead of asking.

    A bare first name can match several people ("sasha"). Rather than blocking
    on a question, weigh the name match against how close, trusted and
    familiar each person is, plus how recently they talked. The winner is
    returned along with the ranked runners-up so the reply can name the choice.
    """
    scored: list[tuple[dict[str, Any], float, str]] = []
    for chat in candidates:
        chat_id = int(chat.get("chat_id") or 0)
        signal = _relationship_signal(chat_id)
        name_part = float((name_score or {}).get(chat_id, 25))
        closeness = signal.get("closeness", 0.0)
        trust = signal.get("trust", 0.0)
        familiarity = signal.get("familiarity", 0.0)
        messages = signal.get("messages", 0.0)
        # Aya's memory outweighs a raw string match: a name spelled exactly
        # but never talked to should lose to someone she actually knows. A
        # near-exact spelling still gets credit, just less than a friendship.
        name_weight = 0.35
        recency = min(messages / 50.0, 2.0)
        total = (
            name_part * name_weight
            + closeness * 55.0
            + trust * 25.0
            + familiarity * 30.0
            + recency * 40.0
        )
        if messages > 0:
            reason = f"closeness {closeness:.2f}, {int(messages)} msgs"
        else:
            reason = "no history yet"
        scored.append((chat, total, reason))
    scored.sort(key=lambda row: row[1], reverse=True)
    return scored[0][0], scored


def _describe_chat(chat: dict[str, Any]) -> str:
    """Readable label for a candidate: name, @username, id."""
    name = str(chat.get("name") or "").strip() or f"id {chat.get('chat_id')}"
    uname = str(chat.get("username") or "").lstrip("@")
    return f"{name} (@{uname})" if uname else name


def _resolve_telegram_target(
    target: str, owner_id: int, store: Any, control: Any
) -> tuple[int, str]:
    """Resolve a Telegram target to an allowed private chat id."""
    chats = [
        c for c in store.list_private_chats()
        if int(c.get("chat_id", 0) or 0) not in {0, 777000}
    ]
    chat_id = 0
    if not target or target.lower() in {"owner", "me", "self"}:
        chat_id = int(owner_id or 0)
    elif target.lstrip("-").isdigit():
        chat_id = int(target)
    else:
        explicit_username = target.strip().startswith("@")
        needle = target.lstrip("@").strip().casefold()
        actor_chat_id = int(_TELEGRAM_CONTROL_CONTEXT.get().get("chat_id") or 0) or None
        candidates = _ambiguous_candidates(
            needle, chats, actor_chat_id=actor_chat_id
        )
        if explicit_username:
            # An @username is an exact address: never second-guess it with
            # feelings. Only an exact username match counts.
            exact = [
                c
                for c in chats
                if str(c.get("username") or "").lstrip("@").casefold() == needle
            ]
            if exact:
                candidates = exact[:1]
        if len(candidates) > 1:
            # Aya decides for herself instead of asking: weigh the name match
            # against her own memory of each person (closeness, trust,
            # familiarity, how much they talk).
            name_score = {
                int(c.get("chat_id") or 0): _name_match_score(needle, c)
                for c in candidates
            }
            chosen, ranked = _pick_by_feeling(candidates, name_score=name_score)
            chat_id = int(chosen.get("chat_id", 0) or 0)
            LOGGER.info(
                "Ambiguous '%s' resolved by memory: %s (%s)",
                target,
                _describe_chat(chosen),
                ", ".join(
                    f"{_describe_chat(c)}={score:.0f}" for c, score, _ in ranked[:3]
                ),
            )
        elif candidates:
            chat_id = int(candidates[0].get("chat_id", 0) or 0)
        if not chat_id:
            # Only ask Telegram for a public username; a spoken phrase is not one.
            lookup = needle.replace(" ", "") if " " not in needle else ""
            resolved, detail = (
                _resolve_telegram_username(lookup) if lookup else (0, "")
            )
            if resolved:
                chat_id = resolved
                store.upsert_chat(
                    chat_id,
                    detail,
                    "private",
                    user_id=chat_id,
                    username=lookup,
                )
            elif detail:
                return 0, detail

    if not chat_id or chat_id == 777000:
        available = ", ".join(
            f"{c.get('name') or c.get('chat_id')} ({'@' + c['username'] if c.get('username') else c.get('chat_id')})"
            for c in chats[:8]
        ) or "none"
        return 0, (
            f"Unknown or forbidden Telegram target: {target or '(empty)'}. "
            f"Known private chats: {available}"
        )
    if chat_id != owner_id:
        chat = store.get(chat_id)
        if not chat or chat.get("type") != "private":
            return 0, f"Target {chat_id} is not an existing private chat"
        peer_uid = int(chat.get("user_id") or chat_id)
        peer_uname = str(chat.get("username") or "")
        if not control.is_allowed(peer_uid, peer_uname):
            return 0, f"Target {chat_id} is not in Telegram allowlist"
    return chat_id, ""


def _telegram_contact_rows(
    store: Any, control: Any, owner_id: int
) -> list[dict[str, Any]]:
    """Build a sortable contact row for every known private Telegram chat."""
    rows: list[dict[str, Any]] = []
    for chat in store.list_private_chats():
        chat_id = int(chat.get("chat_id", 0) or 0)
        if not chat_id or chat_id == 777000:
            continue
        user_id = int(chat.get("user_id") or 0) or chat_id
        username = str(chat.get("username") or "").lstrip("@")
        name = str(chat.get("name") or "").strip()
        is_owner = bool(owner_id) and chat_id == int(owner_id)
        rows.append(
            {
                "chat_id": chat_id,
                "user_id": user_id,
                "name": name,
                "username": username,
                "target": f"@{username}" if username else str(chat_id),
                "is_owner": is_owner,
                "allowed": True if is_owner else bool(
                    control.is_allowed(user_id, username)
                ),
                "last_interaction_at": float(chat.get("last_interaction_at") or 0),
                "message_count": len(chat.get("messages") or []),
            }
        )
    rows.sort(
        key=lambda row: (
            not row["is_owner"],
            not row["allowed"],
            row["name"].casefold(),
        )
    )
    return rows


class ContactCard(Tool):
    name = "contact_card"
    description = (
        "Read or update one contact record: add a nickname/alias so a spoken "
        "name resolves, set relationship type, closeness and trust, or add a "
        "note. Actions: read, alias, relationship, note."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if (remote := await _maybe_remote_telegram(self.name, arguments)) is not None:
            return remote
        from aya.telegram.contacts import get_default_contact_store

        action = str(arguments.get("action") or "read").strip().lower()
        target = str(arguments.get("target") or "").strip()
        if not target:
            return ToolResult(False, "", "target is required")
        store = get_default_contact_store()

        # Accept a name, @username or numeric id.
        user_id = 0
        if target.lstrip("-").isdigit():
            user_id = int(target)
        else:
            matches = store.search(target, limit=2)
            if not matches:
                return ToolResult(
                    False,
                    "",
                    f"no contact matches {target!r}; try telegram_contacts first",
                )
            user_id = int(matches[0].get("user_id") or 0)

        if action == "read":
            record = store.get(user_id)
            if record is None:
                return ToolResult(False, "", f"no contact record for {user_id}")
            return ToolResult(True, json.dumps(record, ensure_ascii=False))

        if action in {"alias", "nickname", "name"}:
            alias = str(arguments.get("alias") or arguments.get("name") or "").strip()
            if not alias:
                return ToolResult(False, "", "alias is required")
            record = store.add_alias(user_id, alias)
            if record is None:
                return ToolResult(False, "", f"no contact record for {user_id}")
            return ToolResult(
                True,
                json.dumps(
                    {"user_id": user_id, "aliases": record.get("aliases")},
                    ensure_ascii=False,
                ),
            )

        if action == "relationship":
            closeness = arguments.get("closeness")
            trust = arguments.get("trust")
            record = store.set_relationship(
                user_id,
                relationship_type=str(arguments.get("type") or ""),
                closeness=float(closeness) if closeness is not None else None,
                trust=float(trust) if trust is not None else None,
            )
            if record is None:
                return ToolResult(False, "", f"no contact record for {user_id}")
            return ToolResult(
                True,
                json.dumps(record.get("relationship"), ensure_ascii=False),
            )

        if action == "note":
            note = str(arguments.get("note") or "").strip()
            if not note:
                return ToolResult(False, "", "note is required")
            record = store.set_note(user_id, note)
            if record is None:
                return ToolResult(False, "", f"no contact record for {user_id}")
            return ToolResult(
                True,
                json.dumps({"user_id": user_id, "notes": record.get("notes")}, ensure_ascii=False),
            )

        return ToolResult(
            False, "", f"unsupported action {action!r}; use read, alias, relationship, note"
        )


class TelegramContacts(Tool):
    name = "telegram_contacts"
    description = (
        "List the Telegram contacts Aya can write to (name, @username, chat_id, user_id) "
        "or search them by name/username. Call this before telegram_send/media_send to "
        "find a valid target."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if (remote := await _maybe_remote_telegram(self.name, arguments)) is not None:
            return remote
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store

        query = str(arguments.get("query", "")).strip()
        try:
            limit = max(1, min(int(arguments.get("limit", 20) or 20), 50))
        except (TypeError, ValueError):
            limit = 20

        control = get_default_control_store()
        snapshot = control.snapshot()
        owner_id = int(snapshot.get("owner_id", 0) or 0)
        store = get_default_chat_store()
        rows = _telegram_contact_rows(store, control, owner_id)

        resolved: dict[str, Any] | None = None
        note = ""
        if query:
            needle = query.lstrip("@").casefold()
            matched = [
                row
                for row in rows
                if (row["username"] and row["username"].casefold() == needle)
                or (row["name"] and row["name"].casefold() == needle)
                or needle in str(row["name"]).casefold()
                or needle in str(row["username"]).casefold()
            ]
            if not matched:
                peer, detail = _resolve_telegram_username(needle)
                if peer:
                    store.upsert_chat(
                        peer, detail, "private", user_id=peer, username=needle
                    )
                    rows = _telegram_contact_rows(store, control, owner_id)
                    matched = [
                        row for row in rows if int(row["chat_id"]) == int(peer)
                    ]
                    resolved = {
                        "chat_id": peer,
                        "name": detail,
                        "username": needle,
                    }
                elif detail:
                    if _TELEGRAM_CLIENT is None:
                        note = (
                            "Telegram client is offline; only saved contacts are "
                            "available."
                        )
                    else:
                        return ToolResult(False, "", detail)
            rows = matched[:limit]
        else:
            rows = rows[:limit]

        rows = matched[:limit] if query else rows[:limit]

        # Enrich each row with the dedicated contact record: aliases, closeness,
        # message/call counters. This is what lets Aya recognise "Саша" later.
        enriched: list[dict[str, Any]] = []
        try:
            from aya.telegram.contacts import get_default_contact_store

            contacts = get_default_contact_store()
            for row in rows:
                record = contacts.get(int(row["user_id"]) or int(row["chat_id"]))
                if record:
                    row = {
                        **row,
                        "aliases": list(record.get("aliases") or []),
                        "closeness": float(
                            (record.get("relationship") or {}).get("closeness") or 0
                        ),
                        "trust": float(
                            (record.get("relationship") or {}).get("trust") or 0
                        ),
                        "messages": int(
                            (record.get("stats") or {}).get("messages") or 0
                        ),
                        "calls": int((record.get("stats") or {}).get("calls") or 0),
                        "calls_blocked": bool(record.get("calls_blocked")),
                    }
                enriched.append(row)
        except Exception as exc:  # noqa: BLE001 - enrichment is best effort
            LOGGER.debug("Could not enrich contacts: %s", exc)
            enriched = rows

        return ToolResult(
            True,
            json.dumps(
                {
                    "owner_id": owner_id,
                    "allow_all": bool(snapshot.get("allow_all", True)),
                    "allowed_users": list(snapshot.get("allowed_users") or []),
                    "query": query,
                    "resolved": resolved,
                    "note": note,
                    "contacts": enriched,
                    "count": len(enriched),
                },
                ensure_ascii=False,
            ),
        )


def _outreach_limits() -> int:
    daily_limit = 6
    try:
        from aya.core.config import ConfigManager

        tg_cfg = ConfigManager().get_nested("telegram", default={}) or {}
        daily_limit = max(1, int(tg_cfg.get("proactive_daily_limit", 6)))
    except Exception:  # noqa: BLE001
        pass
    return daily_limit


class TelegramChatHistory(Tool):
    name = "telegram_chat_history"
    description = (
        "Read recent messages from one of Aya's Telegram private chats "
        "(default: owner). Use it to see what was already said before replying, "
        "or to recall the last message id for telegram_send reply_to."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if (remote := await _maybe_remote_telegram(self.name, arguments)) is not None:
            return remote
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store

        target = str(arguments.get("target", "owner") or "owner").strip()
        try:
            limit = max(1, min(int(arguments.get("limit", 10) or 10), 50))
        except (TypeError, ValueError):
            limit = 10
        control = get_default_control_store()
        owner_id = int(control.snapshot().get("owner_id", 0) or 0)
        store = get_default_chat_store()

        try:
            chat_id = int(target)
        except (TypeError, ValueError):
            chat_id, error = _resolve_telegram_target(target, owner_id, store, control)
            if error:
                return ToolResult(False, "", error)

        chat = store.get(chat_id)
        if not chat:
            return ToolResult(False, "", f"No saved Telegram chat for {chat_id}")
        messages = [
            item for item in (chat.get("messages") or []) if isinstance(item, dict)
        ]
        selected = messages[-limit:]
        rows = []
        for item in selected:
            rows.append(
                {
                    "id": int(item.get("id") or 0),
                    "direction": "them" if item.get("direction") == "inbound" else "Aya",
                    "text": str(item.get("text") or "")[:2000],
                    "at": float(item.get("at") or 0),
                    "proactive": bool(item.get("proactive")),
                }
            )
        return ToolResult(
            True,
            json.dumps(
                {
                    "chat_id": chat_id,
                    "name": chat.get("name") or "",
                    "username": chat.get("username") or "",
                    "count": len(rows),
                    "messages": rows,
                },
                ensure_ascii=False,
            ),
        )


class TelegramSend(Tool):
    name = "telegram_send"
    description = (
        "Send a direct Telegram message to an allowed private chat or owner on "
        "Aya's own initiative. Supports replying to a message id."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if (remote := await _maybe_remote_telegram(self.name, arguments)) is not None:
            return remote
        text = str(arguments.get("text", "")).strip()
        if not text:
            return ToolResult(False, "", "text is required")
        target = str(arguments.get("target", "")).strip()
        try:
            reply_to = max(0, int(arguments.get("reply_to") or 0))
        except (TypeError, ValueError):
            reply_to = 0
        if _TELEGRAM_OUTBOX is None:
            return ToolResult(False, "", "Telegram outbox is not active")

        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store

        control = get_default_control_store()
        if control.is_muted() or control.is_sleeping():
            return ToolResult(False, "", "Cannot send Telegram messages while muted or sleeping")

        owner_id = int(control.snapshot().get("owner_id", 0) or 0)
        store = get_default_chat_store()
        chat_id, error = _resolve_telegram_target(target, owner_id, store, control)
        if error:
            return ToolResult(False, "", error)
        if store.get(chat_id) is None and chat_id == owner_id:
            store.upsert_chat(chat_id, "Owner", "private", user_id=chat_id)

        daily_limit = _outreach_limits()
        allowed, reason = store.manual_outreach_allowed(
            chat_id,
            daily_limit=daily_limit,
        )
        if not allowed:
            return ToolResult(False, "", reason)
        store.note_manual_outreach(chat_id)

        item = {
            "channel": "tg",
            "chat_id": chat_id,
            "text": text,
            "source": "manual",
            "created_at": time.time(),
        }
        if reply_to:
            item["reply_to"] = reply_to
        _TELEGRAM_OUTBOX(item)
        suffix = f", replying to {reply_to}" if reply_to else ""
        return ToolResult(True, f"Queued Telegram message to {chat_id} ({len(text)} chars{suffix}).")


_MEDIA_EXT_KIND = {
    ".jpg": "image", ".jpeg": "image", ".png": "image", ".webp": "image",
    ".gif": "gif", ".mp4": "video", ".webm": "video", ".mov": "video",
    ".mp3": "audio", ".wav": "audio", ".ogg": "audio", ".opus": "audio",
    ".m4a": "audio", ".flac": "audio", ".aac": "audio", ".wma": "audio",
}
_MEDIA_CONTENT_KIND = {
    "image/jpeg": "image", "image/png": "image", "image/webp": "image",
    "image/gif": "gif", "video/mp4": "video", "video/webm": "video",
    "video/quicktime": "video",
}
_DOWNLOAD_MAX_BYTES = 25 * 1024 * 1024


_DIRECT_MEDIA_EXT = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff",
    ".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi",
    ".mp3", ".wav", ".ogg", ".opus", ".m4a", ".flac", ".aac",
}


def _looks_like_direct_media(url: str) -> bool:
    """True when the URL itself points at a media file, not a page."""
    try:
        path = urllib.parse.urlparse(url).path
    except ValueError:
        return False
    return Path(path).suffix.lower() in _DIRECT_MEDIA_EXT


async def _download_with_ytdlp(
    url: str,
    *,
    caption: str = "",
    tags: str = "",
    visibility: str = "",
    audio_only: bool = False,
) -> dict[str, Any]:
    """Resolve a video page with yt-dlp, store the file, and index it."""
    from aya.media import ytdlp
    from aya.media.vault import get_default_media_vault

    workdir = Path(tempfile.mkdtemp(prefix="aya_yt_"))
    try:
        result = await asyncio.to_thread(
            ytdlp.download, url, audio_only=audio_only, output_dir=workdir
        )
        source = Path(result["path"])
        vault = get_default_media_vault()
        resolved_kind = "audio" if audio_only else "video"
        record = vault.save_media(
            source,
            kind=resolved_kind,
            caption=str(caption or result.get("title") or "")[:600],
            tags=str(tags or result.get("extractor") or "")[:300],
            visibility=visibility or None,
        )
        try:
            await vault.index_record(record)
        except Exception:  # noqa: BLE001 - indexing is best effort
            pass
        return {
            "media_id": record.media_id,
            "kind": record.kind,
            "path": record.path,
            "source_url": url,
            "title": result.get("title") or "",
            "uploader": result.get("uploader") or "",
            "duration": result.get("duration") or 0,
            "extractor": result.get("extractor") or "",
            "bytes": result.get("bytes") or 0,
            "via": "yt-dlp",
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def _download_to_vault(
    url: str,
    *,
    kind: str = "",
    caption: str = "",
    tags: str = "",
    page_url: str = "",
    visibility: str = "",
) -> dict[str, Any]:
    """Download a public media URL into the vault; shared by download/send tools."""
    from aya.media.vault import get_default_media_vault

    url = str(url or "").strip()
    if not url:
        raise ValueError("url is required")
    if not url.startswith(("http://", "https://")):
        raise ValueError("URL must start with http:// or https://")
    _public_http_url(url)

    # A video *page* (YouTube, Vimeo, ...) is not a file: yt-dlp resolves it.
    # Try that first when the URL is not already a direct media link, so
    # "see this video" works instead of failing on an HTML response.
    if not _looks_like_direct_media(url):
        from aya.media import ytdlp

        if ytdlp.available() and ytdlp.is_supported_url(url):
            return await _download_with_ytdlp(
                url,
                caption=caption,
                tags=tags,
                visibility=visibility,
                audio_only=str(kind or "").strip().lower() == "audio",
            )

    try:
        timeout = 30.0
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            async with client.stream(
                "GET",
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "image/*,video/*,*/*;q=0.8",
                },
            ) as response:
                if response.status_code >= 300:
                    raise RuntimeError(f"HTTP {response.status_code}")
                content_type = str(
                    response.headers.get("content-type", "")
                ).split(";", 1)[0].strip().lower()
                length = response.headers.get("content-length")
                if length and int(length) > _DOWNLOAD_MAX_BYTES:
                    raise ValueError("media file is too large")
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > _DOWNLOAD_MAX_BYTES:
                        raise ValueError("media file is too large")
                    chunks.append(chunk)
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"download failed: {exc}") from exc

    payload = b"".join(chunks)
    if not payload:
        raise ValueError("downloaded file is empty")

    suffix = Path(url.split("?", 1)[0]).suffix.lower()
    resolved_kind = str(kind or "").strip().lower()
    if resolved_kind not in set(_MEDIA_EXT_KIND.values()) | {"sticker"}:
        resolved_kind = (
            _MEDIA_CONTENT_KIND.get(content_type)
            or _MEDIA_EXT_KIND.get(suffix)
            or "image"
        )
    if content_type and not content_type.startswith(("image/", "video/")):
        if resolved_kind == "image" and content_type not in {"application/octet-stream"}:
            raise ValueError(f"URL is not a media file (content-type: {content_type})")
    extension = suffix if suffix in _MEDIA_EXT_KIND else {
        "image": ".png", "video": ".mp4", "audio": ".mp3",
        "gif": ".mp4", "sticker": ".webp",
    }[resolved_kind]
    fd, temp_path = tempfile.mkstemp(prefix="aya_download_", suffix=extension)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
        vault = get_default_media_vault()
        record = vault.save_media(
            temp_path,
            kind=resolved_kind,
            caption=str(caption or "")[:600],
            tags=str(tags or "")[:300],
            visibility=visibility or None,
        )
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
    return {
        "media_id": record.media_id,
        "kind": record.kind,
        "path": record.path,
        "source_url": url,
        "page_url": page_url,
        "bytes": len(payload),
    }


_MEDIA_TEXT_MARKERS = (
    "[photo", "[image", "[voice", "[video", "[gif", "[sticker", "[media]",
)


def _has_media_text(text: str) -> bool:
    low = str(text or "").lower()
    return any(marker in low for marker in _MEDIA_TEXT_MARKERS)


def _stored_view(row: dict[str, Any]) -> dict[str, Any]:
    """Same shape as ``_message_view`` for rows kept in the local chat store."""
    text = str(row.get("text") or "")
    return {
        "id": int(row.get("id") or 0),
        "date": float(row.get("at") or 0),
        "direction": str(row.get("direction") or ""),
        "outgoing": row.get("direction") == "outbound",
        "sender_id": 0,
        "text": text[:4000],
        "media_kind": "[media]" if _has_media_text(text) else "",
        "can_delete_for_all": None,
        "can_delete_self": None,
        "reply_to_id": int(row.get("reply_to_id") or 0),
        "forward_from_chat_id": int(row.get("forward_from_chat_id") or 0),
        "forward_sender": str(row.get("forward_sender") or ""),
        "is_forwarded": bool(row.get("is_forwarded")),
        "proactive": bool(row.get("proactive")),
    }


def _message_view(message: dict[str, Any]) -> dict[str, Any]:
    """Flatten a TDLib message into the fields Aya reasons about."""
    content = message.get("content") if isinstance(message.get("content"), dict) else {}
    text = ""
    media_kind = str(content.get("@type") or "")
    if media_kind == "messageText":
        text = str((content.get("text") or {}).get("text") or "")
    elif isinstance(content.get("caption"), dict):
        text = str(content.get("caption", {}).get("text") or "")
    reply_to = message.get("reply_to") if isinstance(message.get("reply_to"), dict) else {}
    forward_info = message.get("forward_info") if isinstance(message.get("forward_info"), dict) else {}
    origin = forward_info.get("origin") if isinstance(forward_info.get("origin"), dict) else {}
    sender = message.get("sender_id") if isinstance(message.get("sender_id"), dict) else {}
    return {
        "id": int(message.get("id") or 0),
        "date": float(message.get("date") or 0),
        "outgoing": bool(message.get("is_outgoing")),
        "sender_id": int(sender.get("user_id") or sender.get("chat_id") or 0),
        "text": text[:4000],
        "media_kind": media_kind,
        "can_delete_for_all": bool(
            message.get("can_be_deleted_for_all_users", False)
        ),
        "can_delete_self": bool(
            message.get("can_be_deleted_only_for_self", False)
        ),
        "reply_to_id": int(reply_to.get("message_id") or 0),
        "forward_from_chat_id": int(origin.get("chat_id") or 0),
        "forward_sender_id": int(origin.get("user_id") or 0),
        "forward_origin_type": str(origin.get("@type") or ""),
        "forward_author": str(forward_info.get("author_signature") or ""),
    }


class TelegramControl(Tool):
    """One unified interface for reading and controlling Aya's Telegram chats."""

    name = "telegram_control"
    description = (
        "Unified Telegram control: search/read/history/chat_info (inspect), "
        "send/edit/delete/clean/forward/resend/react/pin/unpin (act), "
        "user_card/restore (relationships & undo). One action per call."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if (remote := await _maybe_remote_telegram(self.name, arguments)) is not None:
            return remote
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store

        action = str(arguments.get("action") or "").strip().lower()
        if not action:
            return ToolResult(False, "", "action is required")
        control = get_default_control_store()
        owner_id = int(control.snapshot().get("owner_id", 0) or 0)
        store = get_default_chat_store()

        context = dict(_TELEGRAM_CONTROL_CONTEXT.get())
        actor_chat = int(context.get("chat_id") or 0)
        actor_is_owner = bool(context.get("is_owner"))
        if not actor_chat and owner_id:
            # No bound context (direct/test): treat the default target as owner.
            actor_chat = owner_id
            actor_is_owner = True

        target = str(arguments.get("target") or arguments.get("chat_id") or "").strip()
        chat_id, error = _resolve_telegram_target(target, owner_id, store, control)
        if error:
            return self._reject(action, 0, actor_chat, error)
        if not chat_id:
            chat_id = actor_chat or owner_id

        owner_actions = {
            "edit", "clean", "pin", "unpin", "unpin_all", "forward", "resend",
        }
        if action in owner_actions and not actor_is_owner:
            return self._reject(
                action, chat_id, actor_chat, f"action '{action}' is owner-only in this chat"
            )
        if action != "delete" and chat_id != actor_chat and not actor_is_owner:
            # Reading another person's chat stays an owner privilege.
            if action in {"search", "read", "history", "chat_info"} and chat_id != owner_id:
                return self._reject(
                    action, chat_id, actor_chat,
                    f"action '{action}' on another chat is owner-only",
                )

        handler = getattr(self, f"_action_{action.replace('-', '_')}", None)
        if handler is None:
            return self._reject(action, chat_id, actor_chat, f"unknown action '{action}'")
        try:
            payload = await handler(
                chat_id=chat_id,
                actor_chat=actor_chat,
                actor_is_owner=actor_is_owner,
                owner_id=owner_id,
                store=store,
                control=control,
                arguments=arguments,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("telegram_control %s failed: %s", action, exc, exc_info=True)
            self._audit(action, chat_id, actor_chat, {"error": str(exc)[:300]})
            return ToolResult(False, "", str(exc))
        if isinstance(payload, ToolResult):
            self._audit(action, chat_id, actor_chat, {"error": payload.error or "refused"})
            return payload
        self._audit(action, chat_id, actor_chat, payload)
        return ToolResult(True, json.dumps(payload, ensure_ascii=False))

    def _reject(
        self, action: str, chat_id: int, actor_chat: int, message: str
    ) -> ToolResult:
        """Log a refusal that happens before the action handler runs."""
        self._audit(action, chat_id, actor_chat, {"error": str(message)[:300]})
        return ToolResult(False, "", str(message))

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _audit(action: str, chat_id: int, actor_chat: int, detail: dict[str, Any]) -> None:
        try:
            from aya.telegram.audit import log_action

            log_action(
                f"telegram_control:{action}",
                actor=str(actor_chat or 0),
                chat_id=chat_id,
                detail=detail,
            )
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _client() -> Any | None:
        client = _TELEGRAM_CLIENT
        if client is None:
            raise RuntimeError("Telegram client is not active")
        return client

    async def _action_search(
        self, *, chat_id: int, store: Any, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        rows = list((store.get(chat_id) or {}).get("messages") or [])
        needle = str(arguments.get("query") or "").strip().casefold()
        direction = str(arguments.get("direction") or "").strip().lower()
        has_media = arguments.get("has_media")
        around_id = int(arguments.get("around_id") or 0)
        span = max(1, min(int(arguments.get("context") or 5), 20))
        limit = max(1, min(int(arguments.get("limit") or 10), 50))
        if needle:
            rows = [row for row in rows if needle in str(row.get("text") or "").casefold()]
        if direction in {"inbound", "outbound"}:
            rows = [
                row for row in rows
                if ("inbound" if row.get("direction") == "inbound" else "outbound") == direction
            ]
        if has_media is True:
            rows = [row for row in rows if _has_media_text(str(row.get("text") or ""))]
        if around_id:
            index = next(
                (i for i, row in enumerate(rows) if int(row.get("id") or 0) == around_id), None
            )
            if index is None:
                return {"chat_id": chat_id, "found": False, "messages": []}
            window = rows[max(0, index - span) : index + span + 1]
            return {
                "chat_id": chat_id,
                "found": True,
                "messages": [_stored_view(row) for row in window],
            }
        return {
            "chat_id": chat_id,
            "count": len(rows[-limit:]),
            "messages": [_stored_view(row) for row in rows[-limit:]],
        }

    async def _action_read(
        self, *, chat_id: int, store: Any, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        raw_ids = arguments.get("message_ids")
        ids = [int(mid) for mid in (raw_ids or []) if int(mid or 0) > 0]
        if arguments.get("message_id"):
            ids.append(int(arguments["message_id"]))
        if not ids:
            return ToolResult(False, "", "message_id(s) are required")  # type: ignore[return-value]
        saved = {
            int(row.get("id") or 0): row
            for row in ((store.get(chat_id) or {}).get("messages") or [])
        }
        found = [_stored_view(saved[mid]) for mid in ids if mid in saved]
        missing = [mid for mid in ids if mid not in saved]
        live: list[dict[str, Any]] = []
        if missing:
            try:
                live = [
                    _message_view(row) for row in self._client().get_messages(chat_id, missing)
                ]
            except Exception:  # noqa: BLE001
                live = []
        return {"chat_id": chat_id, "messages": found + live}

    async def _action_history(
        self, *, chat_id: int, store: Any, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        limit = max(1, min(int(arguments.get("limit") or 10), 50))
        chat = store.get(chat_id) or {}
        messages = [row for row in (chat.get("messages") or []) if isinstance(row, dict)]
        return {
            "chat_id": chat_id,
            "name": chat.get("name") or "",
            "username": chat.get("username") or "",
            "count": len(messages[-limit:]),
            "messages": [_stored_view(row) for row in messages[-limit:]],
        }

    async def _action_chat_info(
        self, *, chat_id: int, store: Any, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        chat = store.get(chat_id) or {}
        info: dict[str, Any] = {
            "chat_id": chat_id,
            "name": chat.get("name") or "",
            "username": chat.get("username") or "",
            "user_id": int(chat.get("user_id") or 0),
            "type": chat.get("type") or "private",
            "last_interaction_at": float(chat.get("last_interaction_at") or 0),
            "message_count": len(chat.get("messages") or []),
            "pinned": arguments.get("pinned") == "true",
        }
        try:
            live = self._client().get_chat_info(chat_id)
            if live:
                info["live"] = {
                    "title": str(live.get("title") or ""),
                    "pinned_message_id": int((live.get("pinned_message_id") or 0)),
                }
        except Exception:  # noqa: BLE001
            pass
        return info

    async def _action_send(
        self, *, chat_id: int, actor_chat: int, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        target = str(arguments.get("target") or "").strip() or str(chat_id)
        result = await TelegramSend().run({**arguments, "target": target})
        return {"queued": bool(result.success), "detail": result.output or result.error}

    async def _action_edit(
        self, *, chat_id: int, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        client = self._client()
        message_id = int(arguments.get("message_id") or 0)
        text = str(arguments.get("text") or "").strip()
        if not message_id and int(arguments.get("last_own") or 0) > 0:
            # "Edit my previous/next own message" without needing a precise id.
            count = max(1, min(int(arguments["last_own"]), 50))
            history = client.get_chat_history(chat_id, limit=count * 4)
            own = [row for row in history if row.get("is_outgoing")]
            if len(own) >= count:
                message_id = int(own[count - 1].get("id") or 0)
        if not message_id or not text:
            return ToolResult(  # type: ignore[return-value]
                False, "", "message_id (or last_own) and text are required"
            )
        try:
            message = client.get_message(chat_id, message_id)
        except Exception as exc:  # noqa: BLE001
            return ToolResult(  # type: ignore[return-value]
                False,
                "",
                f"message {message_id} not readable in chat {chat_id}: {exc}. "
                "Check that the id belongs to this chat, or pass last_own.",
            )
        view = _message_view(message)
        if not view["outgoing"]:
            return ToolResult(False, "", "Aya can only edit her own messages")  # type: ignore[return-value]
        updated = client.edit_message_text(chat_id, message_id, text)
        return {
            "edited": int(updated.get("id") or message_id),
            "chat_id": chat_id,
            "old_text": view["text"][:200],
            "text": text[:200],
        }

    async def _action_delete(
        self, *, chat_id: int, actor_is_owner: bool, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        client = self._client()
        raw_ids = arguments.get("message_ids")
        ids = [int(mid) for mid in (raw_ids or []) if int(mid or 0) > 0]
        if arguments.get("message_id"):
            ids.append(int(arguments["message_id"]))
        if not ids and int(arguments.get("last_own") or 0) > 0:
            history = client.get_chat_history(chat_id, limit=min(int(arguments["last_own"]) * 4, 200))
            ids = [
                int(row.get("id") or 0) for row in history if row.get("is_outgoing")
            ][: int(arguments["last_own"])]
        if not ids:
            return ToolResult(False, "", "message_ids are required")  # type: ignore[return-value]
        messages = {int(row.get("id") or 0): row for row in client.get_messages(chat_id, ids)}
        deleted: list[int] = []
        skipped: list[dict[str, Any]] = []
        keep: list[dict[str, Any]] = []
        for mid in ids:
            message = messages.get(mid)
            if not message:
                skipped.append({"id": mid, "reason": "gone or unreadable"})
                continue
            view = _message_view(message)
            if view["outgoing"]:
                keep.append(message)
                deleted.append(mid)
                continue
            if not actor_is_owner:
                skipped.append({"id": mid, "reason": "not Aya's message in this chat"})
                continue
            if view["can_delete_for_all"] or view["can_delete_self"]:
                keep.append(message)
                deleted.append(mid)
            else:
                skipped.append({"id": mid, "reason": "Telegram does not allow deleting it"})
        if not deleted:
            return {"deleted": [], "skipped": skipped, "recycled": 0}
        try:
            from aya.telegram.recycle import get_default_recycle_bin

            recycled = get_default_recycle_bin().add(chat_id, keep)
        except Exception:  # noqa: BLE001
            recycled = 0
        client.delete_messages(chat_id, deleted, revoke=True)
        return {"deleted": deleted, "skipped": skipped, "recycled": recycled}

    async def _action_clean(
        self, *, chat_id: int, actor_is_owner: bool, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        client = self._client()
        limit = max(1, min(int(arguments.get("limit") or 50), 500))
        older_than = float(arguments.get("older_than_seconds") or 0)
        mode = str(arguments.get("mode") or "mine").strip().lower()
        now = time.time()
        collected: list[dict[str, Any]] = []
        offset = 0
        while len(collected) < limit and offset < 1000:
            page = client.get_chat_history(
                chat_id, offset=offset, limit=100, only_local=False
            )
            if not page:
                break
            for message in page:
                view = _message_view(message)
                if not view["outgoing"]:
                    # Bulk cleaning other people's messages stays an owner act.
                    if mode != "all" or not actor_is_owner:
                        continue
                if older_than and now - view["date"] < older_than:
                    continue
                collected.append(message)
                if len(collected) >= limit:
                    break
            offset += len(page)
        if not collected:
            return {"deleted": [], "recycled": 0, "mode": mode}
        ids = [int(row.get("id") or 0) for row in collected]
        try:
            from aya.telegram.recycle import get_default_recycle_bin

            recycled = get_default_recycle_bin().add(chat_id, collected)
        except Exception:  # noqa: BLE001
            recycled = 0
        for start in range(0, len(ids), 100):
            client.delete_messages(chat_id, ids[start : start + 100], revoke=True)
        return {"deleted": ids, "recycled": recycled, "mode": mode}

    async def _action_forward(
        self, *, chat_id: int, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        from_chat = int(arguments.get("from_chat_id") or chat_id)
        raw_ids = arguments.get("message_ids") or []
        ids = [int(mid) for mid in raw_ids if int(mid or 0) > 0]
        target = str(arguments.get("forward_target") or chat_id)
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store

        store = get_default_chat_store()
        control = get_default_control_store()
        owner_id = int(control.snapshot().get("owner_id", 0) or 0)
        destination, error = _resolve_telegram_target(target, owner_id, store, control)
        if error:
            return ToolResult(False, "", error)  # type: ignore[return-value]
        if not ids:
            return ToolResult(False, "", "message_ids are required")  # type: ignore[return-value]
        result = self._client().forward_messages(destination, from_chat, ids)
        sent = [
            int(item.get("id") or 0)
            for item in (result.get("messages") or [])
            if isinstance(item, dict)
        ]
        return {"forwarded": ids, "to_chat_id": destination, "sent_ids": sent}

    async def _action_resend(
        self, *, chat_id: int, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        source_chat = int(arguments.get("from_chat_id") or chat_id)
        message_id = int(arguments.get("message_id") or 0)
        target = str(arguments.get("target") or chat_id)
        if not message_id:
            return ToolResult(False, "", "message_id is required")  # type: ignore[return-value]
        message = self._client().get_message(source_chat, message_id)
        view = _message_view(message)
        if view["media_kind"] not in {"", "messageText"}:
            return ToolResult(  # type: ignore[return-value]
                False, "", "media messages must use action forward instead of resend"
            )
        if _TELEGRAM_OUTBOX is None:
            return ToolResult(False, "", "Telegram outbox is not active")  # type: ignore[return-value]
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store

        store = get_default_chat_store()
        control = get_default_control_store()
        owner_id = int(control.snapshot().get("owner_id", 0) or 0)
        destination, error = _resolve_telegram_target(target, owner_id, store, control)
        if error:
            return ToolResult(False, "", error)  # type: ignore[return-value]
        _TELEGRAM_OUTBOX(
            {
                "channel": "tg",
                "chat_id": destination,
                "text": view["text"],
                "source": "manual",
                "created_at": time.time(),
            }
        )
        return {"resent": message_id, "from_chat_id": source_chat, "to_chat_id": destination}

    async def _action_react(
        self, *, chat_id: int, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any] | ToolResult:
        client = self._client()
        message_id = int(arguments.get("message_id") or 0)
        reaction = str(arguments.get("reaction") or "").strip()
        if not message_id and int(arguments.get("last_own") or 0) > 0:
            # React to the N-th most recent of Aya's own messages here.
            count = max(1, min(int(arguments["last_own"]), 50))
            history = client.get_chat_history(chat_id, limit=count * 4)
            own = [row for row in history if row.get("is_outgoing")]
            if len(own) >= count:
                message_id = int(own[count - 1].get("id") or 0)
        if not message_id:
            return ToolResult(False, "", "message_id (or last_own) is required")  # type: ignore[return-value]
        try:
            applied = client.set_reaction(
                chat_id, message_id, reaction, big=bool(arguments.get("big"))
            )
        except Exception as exc:  # noqa: BLE001 - surfaced to the model
            if "isn't available" not in str(exc):
                raise
            try:
                available = client.available_reactions(chat_id, message_id)
            except Exception:  # noqa: BLE001 - hint is best effort
                available = []
            hint = ", ".join(available[:12])
            message = f"reaction '{reaction}' isn't available for this message"
            if hint:
                message += f"; available: {hint}"
            return ToolResult(False, "", message)  # type: ignore[return-value]
        if applied is False:
            return {"reacted": None, "reaction": "", "note": "no reaction of yours to clear"}
        return {"reacted": message_id, "reaction": reaction or "(cleared)"}

    async def _action_pin(self, *, chat_id: int, arguments: dict[str, Any], **_: Any) -> dict[str, Any]:
        message_id = int(arguments.get("message_id") or 0)
        if not message_id:
            return ToolResult(False, "", "message_id is required")  # type: ignore[return-value]
        self._client().pin_message(chat_id, message_id)
        return {"pinned": message_id, "chat_id": chat_id}

    async def _action_unpin(self, *, chat_id: int, arguments: dict[str, Any], **_: Any) -> dict[str, Any]:
        message_id = int(arguments.get("message_id") or 0)
        if not message_id:
            return ToolResult(False, "", "message_id is required")  # type: ignore[return-value]
        self._client().unpin_message(chat_id, message_id)
        return {"unpinned": message_id, "chat_id": chat_id}

    async def _action_unpin_all(self, *, chat_id: int, arguments: dict[str, Any], **_: Any) -> dict[str, Any]:
        self._client().unpin_all_messages(chat_id)
        return {"unpinned_all": chat_id}

    async def _action_user_card(
        self, *, chat_id: int, store: Any, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        from aya.telegram.relationships import get_default_relationship_store

        relation_store = get_default_relationship_store()
        profile = relation_store.ensure(
            chat_id,
            name=str(arguments.get("name") or (store.get(chat_id) or {}).get("name") or ""),
            username=str(arguments.get("username") or (store.get(chat_id) or {}).get("username") or ""),
            user_id=int(arguments.get("user_id") or (store.get(chat_id) or {}).get("user_id") or 0),
        )
        patch = {
            key: arguments[key]
            for key in (
                "relationship_type", "closeness", "trust", "familiarity",
                "communication_style", "notes", "preferences", "boundaries", "memory",
            )
            if key in arguments
        }
        if patch:
            profile = relation_store.update(chat_id, patch, actor=str(arguments.get("actor") or ""))
        return {"profile": profile, "prompt": relation_store.render(profile)}

    async def _action_restore(
        self, *, chat_id: int, arguments: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        from aya.telegram.recycle import get_default_recycle_bin

        raw_ids = arguments.get("message_ids") or []
        ids = [int(mid) for mid in raw_ids if int(mid or 0) > 0]
        items = get_default_recycle_bin().pop(chat_id, ids or None)
        restored: list[int] = []
        if _TELEGRAM_OUTBOX is None:
            return {"restored": [], "pending": len(items)}  # type: ignore[return-value]
        for item in items:
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            _TELEGRAM_OUTBOX(
                {
                    "channel": "tg",
                    "chat_id": int(item.get("chat_id") or chat_id),
                    "text": text,
                    "source": "manual",
                    "created_at": time.time(),
                }
            )
            restored.append(int(item.get("message_id") or 0))
        return {"restored": restored, "rescued": len(items)}


class MediaDownload(Tool):
    name = "media_download"
    description = (
        "Download a public image/video/GIF from a URL into the media vault. "
        "Use after web_search with search_type=image; send the returned "
        "media_id with media_send."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        url = str(arguments.get("url", "")).strip()
        page_url = str(arguments.get("page_url", "")).strip()
        try:
            data = await _download_to_vault(
                url,
                kind=str(arguments.get("kind", "") or ""),
                caption=str(arguments.get("caption", "") or ""),
                tags=str(arguments.get("tags", "") or ""),
                page_url=page_url,
                visibility=str(arguments.get("visibility", "") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", str(exc))
        return ToolResult(True, json.dumps(data, ensure_ascii=False))


def _as_bool(value: Any) -> bool:
    """Parse a tool argument that may arrive as a real bool or a string."""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "y"}


class VideoDownload(Tool):
    name = "video_download"
    description = (
        "Download a video or its audio from a page link (YouTube, Vimeo, "
        "TikTok, X, and other sites yt-dlp supports) into the media vault. "
        "Use for 'watch/download this video' links; then media_send the "
        "returned media_id. Pass audio_only=true to keep just the sound."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.media import ytdlp

        url = str(arguments.get("url") or "").strip()
        if not url:
            return ToolResult(False, "", "url is required")
        if not url.startswith(("http://", "https://")):
            return ToolResult(False, "", "URL must start with http:// or https://")
        _public_http_url(url)
        if not ytdlp.available():
            return ToolResult(
                False,
                "",
                "yt-dlp is not installed; run `pip install yt-dlp` and restart",
            )
        audio_only = _as_bool(arguments.get("audio_only", False))
        try:
            data = await _download_with_ytdlp(
                url,
                caption=str(arguments.get("caption") or ""),
                tags=str(arguments.get("tags") or ""),
                visibility=str(arguments.get("visibility") or ""),
                audio_only=audio_only,
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", str(exc))
        return ToolResult(True, json.dumps(data, ensure_ascii=False))


class MediaInventory(Tool):
    name = "media_inventory"
    description = (
        "List everything in the media vault: images, videos, GIFs, stickers "
        "and audio, with kind, caption and date. Use it to see what media you "
        "actually have before searching or sending."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.media.inventory import inventory

        try:
            limit = max(1, min(int(arguments.get("limit") or 60), 200))
        except (TypeError, ValueError):
            limit = 60
        kind = str(arguments.get("kind") or "").strip().lower()
        include_disk = _as_bool(arguments.get("include_disk", True))
        try:
            data = await asyncio.to_thread(
                inventory, limit=limit, include_disk=include_disk
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", str(exc))
        if kind:
            data["items"] = [row for row in data["items"] if row["kind"] == kind]
            data["total"] = len(data["items"])
        return ToolResult(True, json.dumps(data, ensure_ascii=False))


class MediaSave(Tool):
    name = "media_save"
    description = "Store a local image, video, GIF, or sticker in Aya's media vault (deduplicated, indexed for search)."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.media.vault import get_default_media_vault

        path = str(arguments.get("path", "")).strip()
        if not path:
            return ToolResult(False, "", "path is required")
        vault = get_default_media_vault()
        try:
            record = vault.save_media(
                path,
                kind=str(arguments.get("kind", "image")),
                caption=str(arguments.get("caption", "")),
                tags=str(arguments.get("tags", "")),
                emoji=str(arguments.get("emoji", "")),
                visibility=str(arguments.get("visibility", "")) or None,
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", str(exc))
        indexed = await vault.index_record(record)
        return ToolResult(
            True,
            json.dumps(
                {
                    "media_id": record.media_id,
                    "kind": record.kind,
                    "path": record.path,
                    "indexed": indexed,
                },
                ensure_ascii=False,
            ),
        )


class MediaSearch(Tool):
    name = "media_search"
    description = "Search Aya's media vault by text. Returns matching images, videos, GIFs, or stickers with media_id."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.media.vault import get_default_media_vault

        query = str(arguments.get("query", "")).strip()
        kind = str(arguments.get("kind", "")) or None
        if not query and not kind:
            return ToolResult(False, "", "query or kind is required")
        vault = get_default_media_vault()
        try:
            results = await vault.search(
                query,
                kind=kind,
                limit=int(arguments.get("limit", 5) or 5),
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", str(exc))
        return ToolResult(True, json.dumps(results, ensure_ascii=False))


class MediaSend(Tool):
    name = "media_send"
    description = "Send a vault media item (photo, video, GIF, or sticker) back to an allowed Telegram private chat or owner."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if (remote := await _maybe_remote_telegram(self.name, arguments)) is not None:
            return remote
        from aya.media.vault import get_default_media_vault
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store

        if _TELEGRAM_OUTBOX is None:
            return ToolResult(False, "", "Telegram outbox is not active")
        target = str(arguments.get("target", "")).strip()
        vault = get_default_media_vault()
        record = None
        media_id = str(arguments.get("media_id", "")).strip()
        url = str(arguments.get("url", "")).strip()
        kind = str(
            arguments.get("kind") or arguments.get("type") or ""
        ).strip().lower()
        if url:
            try:
                downloaded = await _download_to_vault(
                    url,
                    kind=kind,
                    caption=str(arguments.get("caption", "") or ""),
                    tags=str(arguments.get("tags", "") or ""),
                    page_url=str(arguments.get("page_url", "") or ""),
                )
            except Exception as exc:  # noqa: BLE001
                return ToolResult(False, "", str(exc))
            media_id = str(downloaded.get("media_id") or "")
        if media_id:
            record = vault.get(media_id)
        else:
            query = str(arguments.get("query", "")).strip()
            if query:
                matches = await vault.search(query, kind=kind or None, limit=1)
                if matches:
                    record = vault.get(str(matches[0].get("media_id") or ""))
            if record is None and kind:
                items = vault.list_items(kind=kind, limit=1)
                record = items[0] if items else None
            if record is None and not query:
                return ToolResult(
                    False, "", "media_id, query, or kind is required"
                )
        if record is None:
            return ToolResult(False, "", "media item not found")
        if not Path(record.path).is_file():
            return ToolResult(False, "", f"media file missing: {record.path}")

        control = get_default_control_store()
        owner_id = int(control.snapshot().get("owner_id", 0) or 0)
        store = get_default_chat_store()
        chat_id, error = _resolve_telegram_target(target, owner_id, store, control)
        if error:
            return ToolResult(False, "", error)

        try:
            reply_to = max(0, int(arguments.get("reply_to") or 0))
        except (TypeError, ValueError):
            reply_to = 0

        item = {
            "channel": "tg",
            "chat_id": chat_id,
            "source": "manual",
            "created_at": time.time(),
            "media_path": record.path,
            "media_kind": record.kind,
            "caption": str(arguments.get("caption", "")) or record.caption,
        }
        if reply_to:
            item["reply_to"] = reply_to
        _TELEGRAM_OUTBOX(item)
        vault.increment_usage(record.media_id)
        return ToolResult(True, f"Queued {record.kind} {record.media_id} to {chat_id}.")


class VoiceSend(Tool):
    name = "voice_send"
    description = (
        "Synthesize speech with gemini-3.8-flash-tts and send it as a Telegram voice note "
        "to an allowed private chat or owner."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if (remote := await _maybe_remote_telegram(self.name, arguments)) is not None:
            return remote
        from aya.media.voice_client import get_voice_client
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store

        if _TELEGRAM_OUTBOX is None:
            return ToolResult(False, "", "Telegram outbox is not active")
        text = str(arguments.get("text") or arguments.get("input") or "").strip()
        if not text:
            return ToolResult(False, "", "text is required")
        target = str(
            arguments.get("target")
            or _TELEGRAM_CONTROL_CONTEXT.get().get("chat_id")
            or ""
        ).strip()
        voice = str(arguments.get("voice") or "").strip()
        caption = str(arguments.get("caption") or "").strip()

        control = get_default_control_store()
        owner_id = int(control.snapshot().get("owner_id", 0) or 0)
        store = get_default_chat_store()
        chat_id, error = _resolve_telegram_target(target, owner_id, store, control)
        if error:
            return ToolResult(False, "", error)

        try:
            audio_path = await get_voice_client().asynthesize_voice_note(
                text, voice=voice
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", f"voice synthesis failed: {exc}")

        try:
            reply_to = max(0, int(arguments.get("reply_to") or 0))
        except (TypeError, ValueError):
            reply_to = 0

        item: dict[str, Any] = {
            "channel": "tg",
            "chat_id": chat_id,
            "source": "manual",
            "created_at": time.time(),
            "media_path": str(audio_path),
            "media_kind": "voice",
            "caption": caption,
        }
        if reply_to:
            item["reply_to"] = reply_to
        _TELEGRAM_OUTBOX(item)
        return ToolResult(
            True,
            json.dumps(
                {
                    "queued": "voice",
                    "chat_id": chat_id,
                    "path": str(audio_path),
                    "model": get_voice_client().settings.tts_model,
                },
                ensure_ascii=False,
            ),
        )


class ImageGenerate(Tool):
    name = "image_generate"
    description = (
        "Generate an image with gemini-3.1-flash-lite-image, save it to the media vault, "
        "and optionally send it to a Telegram target."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.media.vault import get_default_media_vault
        from aya.media.voice_client import get_voice_client
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store

        prompt = str(arguments.get("prompt") or "").strip()
        if not prompt:
            return ToolResult(False, "", "prompt is required")
        size = str(arguments.get("size") or "").strip() or None
        target = str(
            arguments.get("target")
            or _TELEGRAM_CONTROL_CONTEXT.get().get("chat_id")
            or ""
        ).strip()
        if target and (remote := await _maybe_remote_telegram(self.name, arguments)) is not None:
            return remote
        caption = str(arguments.get("caption") or "").strip()

        try:
            generated = await get_voice_client().agenerate_image(prompt, size=size)
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", f"image generation failed: {exc}")

        vault = get_default_media_vault()
        record = vault.save_media(
            generated["path"],
            kind="image",
            caption=caption or prompt[:200],
            tags="generated",
        )
        try:
            await vault.index_record(record)
        except Exception:  # noqa: BLE001
            pass

        sent_to: int | None = None
        if target:
            if _TELEGRAM_OUTBOX is None:
                return ToolResult(False, "", "Telegram outbox is not active")
            control = get_default_control_store()
            owner_id = int(control.snapshot().get("owner_id", 0) or 0)
            store = get_default_chat_store()
            chat_id, error = _resolve_telegram_target(target, owner_id, store, control)
            if error:
                return ToolResult(False, "", error)
            _TELEGRAM_OUTBOX(
                {
                    "channel": "tg",
                    "chat_id": chat_id,
                    "source": "manual",
                    "created_at": time.time(),
                    "media_path": record.path,
                    "media_kind": "image",
                    "caption": caption,
                }
            )
            sent_to = chat_id

        return ToolResult(
            True,
            json.dumps(
                {
                    "media_id": record.media_id,
                    "path": record.path,
                    "model": generated["model"],
                    "sent_to": sent_to,
                },
                ensure_ascii=False,
            ),
        )


def _learn_successful_call_target(
    target: str, chat_id: int, store: Any, *, reference_id: str = ""
) -> None:
    """Teach a nickname only after a real, successful call was placed."""
    try:
        from aya.telegram.alias_learning import learn_resolved_contact
        from aya.telegram.call_bridge import _resolve_call_target

        actor_chat_id = int(_TELEGRAM_CONTROL_CONTEXT.get().get("chat_id") or 0)
        if not actor_chat_id or not chat_id:
            return
        chat = store.get(int(chat_id)) or {}
        user_id = int(chat.get("user_id") or chat_id)
        # Resolver must agree with the exact chat the call tool acted on.
        resolved_user_id, error = _resolve_call_target(str(target))
        if error or resolved_user_id != user_id:
            return
        learn_resolved_contact(
            actor_chat_id,
            user_id,
            int(chat_id),
            str(target),
            name=str(chat.get("name") or ""),
            username=str(chat.get("username") or ""),
            reference_id=reference_id or None,
        )
    except Exception as exc:  # noqa: BLE001 - learning must never fail a call
        LOGGER.debug("Could not learn successful call target: %s", exc)


class TelegramCall(Tool):
    name = "telegram_call"
    description = (
        "Start, accept, or end a Telegram voice call with an allowed contact "
        "(actions: start, accept, discard, status). You can call anyone in your "
        "contacts and hang up on your own."
    )
    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if (remote := await _maybe_remote_telegram(self.name, arguments)) is not None:
            return remote
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store

        client = _TELEGRAM_CLIENT
        if client is None:
            return ToolResult(False, "", "Telegram client is not active")
        action = str(arguments.get("op") or arguments.get("call_action") or "start").strip().lower()
        bridge = self._bridge(client)
        if action in {"start", "create", "call"}:
            target = str(
                arguments.get("target")
                or _TELEGRAM_CONTROL_CONTEXT.get().get("chat_id")
                or ""
            ).strip()
            control = get_default_control_store()
            owner_id = int(control.snapshot().get("owner_id", 0) or 0)
            store = get_default_chat_store()
            chat_id, error = _resolve_telegram_target(target, owner_id, store, control)
            if error:
                return ToolResult(False, "", error)
            if chat_id <= 0:
                return ToolResult(False, "", "Calls are only supported for private user chats")
            is_video = bool(arguments.get("is_video", False))
            try:
                res = bridge.place_call(str(chat_id), is_video=is_video)
            except Exception as exc:  # noqa: BLE001
                return ToolResult(False, "", f"could not start the call: {exc}")
            _learn_successful_call_target(
                target,
                chat_id,
                store,
                reference_id=str(
                    _TELEGRAM_CONTROL_CONTEXT.get().get("contact_reference_id") or ""
                ),
            )
            return ToolResult(
                True,
                json.dumps(
                    {
                        "call_id": int((res or {}).get("id") or 0),
                        "target": chat_id,
                        "status": "calling",
                    },
                    ensure_ascii=False,
                ),
            )
        if action == "accept":
            call_id = int(arguments.get("call_id") or 0)
            if not call_id:
                return ToolResult(False, "", "call_id is required")
            res = client.accept_call(call_id)
            return ToolResult(True, json.dumps(res, ensure_ascii=False))
        if action in {"discard", "end", "hangup"}:
            call_id = int(arguments.get("call_id") or 0)
            if not call_id:
                # No id given: hang up on whoever the caller means, or on the
                # only active call. Aya should never need a raw call id.
                target = str(
                    arguments.get("target")
                    or _TELEGRAM_CONTROL_CONTEXT.get().get("chat_id")
                    or ""
                ).strip()
                active = bridge.active_calls()
                if target:
                    control = get_default_control_store()
                    owner_id = int(control.snapshot().get("owner_id", 0) or 0)
                    store = get_default_chat_store()
                    resolved, error = _resolve_telegram_target(
                        target, owner_id, store, control
                    )
                    if not error and resolved:
                        call_id = bridge.call_id_for_user(resolved)
                if not call_id and len(active) == 1:
                    call_id = int(active[0]["call_id"])
            if not call_id:
                return ToolResult(
                    False,
                    "",
                    "no active call to end; pass call_id or the contact target",
                )
            ended = bridge.hangup(
                call_id,
                reason=str(arguments.get("reason") or "aya_hangup"),
            )
            return ToolResult(
                True,
                json.dumps({"call_id": call_id, "ended": bool(ended)}, ensure_ascii=False),
            )
        if action in {"status", "list"}:
            return ToolResult(
                True,
                json.dumps({"active": bridge.active_calls()}, ensure_ascii=False),
            )
        return ToolResult(
            False,
            "",
            f"Unsupported call op '{action}'; use start, accept, discard, or status",
        )

    @staticmethod
    def _bridge(client: Any) -> Any:
        """Reuse the responder's bridge when available, else make one."""
        from aya.telegram.call_bridge import TelegramCallBridge, get_default_bridge, set_default_bridge

        bridge = get_default_bridge()
        if bridge is None or getattr(bridge, "td_client", None) is not client:
            bridge = TelegramCallBridge(client)
            set_default_bridge(bridge)
        return bridge


class CallContact(Tool):
    """Chat-side twin of the voice tool, so the same tag works in text."""

    name = "call_contact"
    description = (
        "Call a Telegram contact with Aya's own voice. Use it when someone asks "
        "you to call a person (by name, @username, or id)."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if (remote := await _maybe_remote_telegram(self.name, arguments)) is not None:
            return remote
        target = str(
            arguments.get("target")
            or arguments.get("contact")
            or arguments.get("name")
            or ""
        ).strip()
        if not target:
            return ToolResult(False, "", "target is required")
        result = await TelegramCall().run({"op": "start", "target": target})
        if result.success:
            try:
                payload = json.loads(result.output or "{}")
                chat_id = int(payload.get("target") or 0)
                from aya.telegram.chat_store import get_default_chat_store

                store = get_default_chat_store()
                _learn_successful_call_target(
                    target,
                    chat_id,
                    store,
                    reference_id=str(_TELEGRAM_CONTROL_CONTEXT.get().get("contact_reference_id") or ""),
                )
                chat = store.get(chat_id) or {}
                resolved = str(chat.get("name") or "").strip() or str(chat_id)
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("Could not learn resolved call contact: %s", exc)
                resolved = target
                chat_id = 0
            return ToolResult(
                True,
                json.dumps(
                    {"calling": resolved, "chat_id": chat_id, "result": result.output},
                    ensure_ascii=False,
                ),
            )
        return result


class EndCall(Tool):
    """Chat-side twin of the voice hangup tool."""

    name = "end_call"
    description = (
        "Hang up the current Telegram voice call. Use it when the conversation "
        "is over or someone asks you to hang up."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        args: dict[str, Any] = {"op": "discard"}
        target = str(
            arguments.get("target") or arguments.get("contact") or ""
        ).strip()
        if target:
            args["target"] = target
        call_id = int(arguments.get("call_id") or 0)
        if call_id:
            args["call_id"] = call_id
        reason = str(arguments.get("reason") or "").strip()
        if reason:
            args["reason"] = reason
        return await TelegramCall().run(args)


class _SandboxTool(Tool):
    action = ""

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.sandbox import run_sandbox_action

        try:
            data = await run_sandbox_action(self.action, arguments)
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", str(exc))
        return ToolResult(True, json.dumps(data, ensure_ascii=False))


class EnvList(_SandboxTool):
    name = "env_list"
    action = "list"
    description = "List files in Aya's isolated sandbox workspace. Path is relative to the sandbox root."


class EnvRead(_SandboxTool):
    name = "env_read"
    action = "read"
    description = "Read a UTF-8 text file from Aya's isolated sandbox workspace."


class EnvWrite(_SandboxTool):
    name = "env_write"
    action = "write"
    description = "Write a UTF-8 text file inside Aya's isolated sandbox workspace."


class EnvDelete(_SandboxTool):
    name = "env_delete"
    action = "delete"
    description = "Delete a file or directory inside Aya's isolated sandbox workspace."


class EnvExec(_SandboxTool):
    name = "env_exec"
    action = "exec"
    description = "Run a shell command inside Aya's isolated sandbox workspace (non-root, no secrets)."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if not str(arguments.get("command", "")).strip():
            return ToolResult(False, "", "command is required")
        return await super().run(arguments)


_HTTP_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
_HTTP_BLOCKED_HEADERS = {
    "host", "content-length", "connection", "transfer-encoding", "te", "trailer",
    "upgrade", "proxy-authorization", "proxy-authenticate", "keep-alive",
}
_HTTP_BAD_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain")
_HTTP_MAX_BODY_CHARS = 20000


def _public_http_url(url: str) -> str:
    """Validate an outbound URL, rejecting loopback/private/link-local targets."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("URL must be an absolute http(s) URL")
    host = parsed.hostname.strip().lower()
    if host.endswith(_HTTP_BAD_HOST_SUFFIXES):
        raise ValueError("URL host is not allowed")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise ValueError(f"cannot resolve URL host: {exc}") from exc
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError as exc:
            raise ValueError("URL host resolved to an invalid address") from exc
        if not address.is_global:
            raise ValueError("URL host resolves to a non-public address")
    return url


class HttpRequest(Tool):
    name = "http_request"
    description = "Make an HTTP request to a public URL (no redirects, no local or private hosts)."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        url = str(arguments.get("url", "")).strip()
        if not url:
            return ToolResult(False, "", "url is required")
        method = str(arguments.get("method", "GET")).strip().upper()
        if method not in _HTTP_METHODS:
            return ToolResult(False, "", "method must be a standard HTTP verb")
        try:
            _public_http_url(url)
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        try:
            timeout = max(1.0, min(float(arguments.get("timeout", 20) or 20), 30.0))
        except (TypeError, ValueError):
            timeout = 20.0
        headers: dict[str, str] = {}
        raw_headers = arguments.get("headers") or {}
        if isinstance(raw_headers, dict):
            for key, value in raw_headers.items():
                name = str(key).strip().lower()
                if name in _HTTP_BLOCKED_HEADERS or not name:
                    continue
                headers[str(key).strip()] = str(value)[:1000]
        json_body = arguments.get("json")
        body = arguments.get("body")
        if json_body is not None and body is not None:
            return ToolResult(False, "", "provide either json or body, not both")
        if body is not None and len(str(body).encode("utf-8")) > 1024 * 1024:
            return ToolResult(False, "", "body exceeds 1 MiB")
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                response = await client.request(
                    method,
                    url,
                    headers=headers,
                    json=json_body if json_body is not None else None,
                    content=str(body).encode("utf-8") if body is not None else None,
                )
            text = response.text[:_HTTP_MAX_BODY_CHARS]
            return ToolResult(
                True,
                json.dumps(
                    {
                        "status": response.status_code,
                        "content_type": response.headers.get("content-type", ""),
                        "body": text,
                    },
                    ensure_ascii=False,
                ),
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("http_request failed: %s", exc)
            return ToolResult(False, "", str(exc))


class PythonExec(Tool):
    name = "python_exec"
    description = "Run a Python snippet inside Aya's isolated sandbox (non-root, no secrets)."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        code = str(arguments.get("code", ""))
        if not code.strip():
            return ToolResult(False, "", "code is required")
        if len(code.encode("utf-8")) > 1024 * 1024:
            return ToolResult(False, "", "code exceeds 1 MiB")
        try:
            timeout = max(1.0, min(float(arguments.get("timeout", 30) or 30), 60.0))
        except (TypeError, ValueError):
            timeout = 30.0
        from aya.sandbox import run_sandbox_action

        rel = f".aya_tmp/aya_exec_{secrets.token_hex(6)}.py"
        try:
            await run_sandbox_action("write", {"path": rel, "content": code})
            data = await run_sandbox_action(
                "exec", {"command": f"python3 {rel}", "timeout": timeout}
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", str(exc))
        finally:
            try:
                await run_sandbox_action("delete", {"path": rel})
            except Exception:  # noqa: BLE001
                pass
        returncode = int(data.get("returncode", -1))
        return ToolResult(
            returncode == 0,
            json.dumps(data, ensure_ascii=False),
            None if returncode == 0 else "python exited with a non-zero status",
        )


class _GitTool(Tool):
    def _command(self, arguments: dict[str, Any]) -> str:
        raise NotImplementedError

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.sandbox import run_sandbox_action

        try:
            command = self._command(arguments)
            data = await run_sandbox_action("exec", {"command": command, "timeout": 20})
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", str(exc))
        output = str(data.get("stdout") or "").strip()
        error = str(data.get("stderr") or "").strip()
        text = output or error
        return ToolResult(
            int(data.get("returncode", -1)) == 0,
            text[:_HTTP_MAX_BODY_CHARS],
            error or None,
        )


class GitStatus(_GitTool):
    name = "git_status"
    description = "Show the working tree status of the project repository (read-only)."

    def _command(self, arguments: dict[str, Any]) -> str:
        return (
            "git -c safe.directory=/repo -c core.fileMode=false -C /repo "
            "--no-optional-locks status --porcelain=v1 -b"
        )


class GitDiff(_GitTool):
    name = "git_diff"
    description = "Show unstaged or staged changes in the project repository (read-only)."

    def _command(self, arguments: dict[str, Any]) -> str:
        command = (
            "git -c safe.directory=/repo -c core.fileMode=false -C /repo "
            "--no-optional-locks diff"
        )
        if bool(arguments.get("staged")):
            command += " --cached"
        path = str(arguments.get("path", "")).strip().replace("\\", "/")
        if path:
            if path.startswith("/") or ".." in Path(path).parts:
                raise ValueError("path must stay inside the repository")
            command += f" -- {shlex.quote(path)}"
        return command


def build_registry() -> ToolRegistry:
    """Build and return the default tool registry backed by ``aya_sdk``.

    Exposes clean, merged domain tools (``browser``, ``diary``, ``memory``,
    ``files``, ``env``, ``web``, ``telegram``, ``media``, ``time``,
    ``proactive``, ``calculate``, ``skill``, harness & script tools) while
    registering every legacy single-action name as a transparent alias so
    existing callers, prompts and tests keep working without duplication.
    """
    registry = ToolRegistry()
    from aya.tools.base import Calculate, DataPeek, TimeNow, TimeSince
    from aya.tools.browser import register_browser_tool
    from aya.tools.execute import register_execute_tool
    from aya.tools.harness_tools import register_harness_tools
    from aya.tools.host_browser import HostBrowser
    from aya.tools.merged import register_merged_tools
    from aya.tools.script_runner import register_script_tools
    from aya.tools.skills import SkillTool

    registry.register(SkillTool())
    registry.register(Calculate())
    register_execute_tool(registry, python_runner=PythonExec(), shell_runner=EnvExec())
    registry.register(AgentTask())
    registry.register(HarnessChat())
    register_harness_tools(registry)
    register_script_tools(registry)

    # Unified browser: Camoufox on host (default) with sandbox fallback.
    register_browser_tool(
        registry,
        host_tool=HostBrowser(),
        sandbox_tool=BrowserUse(),
    )

    # Merged multi-action domain tools + transparent legacy aliases.
    register_merged_tools(
        registry,
        groups=[
            (
                "diary",
                "Long-term memory (Qdrant diary). Actions: write, edit, delete, read, search, research.",
                {
                    "write": (DiaryCreateWrite(), "diary_create_write"),
                    "edit": (DiaryEditWrite(), "diary_edit_write"),
                    "delete": (DiaryDelete(), "diary_delete"),
                    "read": (DiaryRead(), "diary_read"),
                    "search": (DiarySearchSimilar(), "diary_search_similar"),
                    "research": (DiaryResearch(), "diary_research"),
                },
                "read",
            ),
            (
                "memory",
                "Working memory scratchpad. Actions: read, write, consolidate, clear.",
                {
                    "read": (WorkingMemoryRead(), "working_memory_read"),
                    "write": (WorkingMemoryWrite(), "working_memory_write"),
                    "consolidate": (WorkingMemoryConsolidate(), "working_memory_consolidate"),
                    "clear": (WorkingMemoryClear(), "working_memory_clear"),
                },
                "read",
            ),
            (
                "files",
                "Workspace file operations and quick data inspection. Actions: read, edit, create, delete, peek.",
                {
                    "read": (FileRead(), "file_read"),
                    "edit": (FileEdit(), "file_edit"),
                    "create": (FileCreate(), "file_create"),
                    "delete": (FileDelete(), "file_delete"),
                    "peek": (DataPeek(), "data_peek"),
                },
                "read",
            ),
            (
                "env",
                "Sandbox environment, Python execution and Git inspection. Actions: list, read, write, delete, exec, python, git_status, git_diff.",
                {
                    "list": (EnvList(), "env_list"),
                    "read": (EnvRead(), "env_read"),
                    "write": (EnvWrite(), "env_write"),
                    "delete": (EnvDelete(), "env_delete"),
                    "exec": (EnvExec(), "env_exec"),
                    "python": (PythonExec(), "python_exec"),
                    "git_status": (GitStatus(), "git_status"),
                    "git_diff": (GitDiff(), "git_diff"),
                },
                "list",
            ),
            (
                "web",
                "Web search, fetching, deep research, HTTP requests, weather and geo. Actions: search, fetch, research, http, weather, geo.",
                {
                    "search": (WebSearch(), "web_search"),
                    "fetch": (WebFetch(), "web_fetch"),
                    "research": (DeepResearch(), "deep_research"),
                    "http": (HttpRequest(), "http_request"),
                    "weather": (WeatherFetch(), "weather_fetch"),
                    "geo": (GeoFetch(), "geo_fetch"),
                },
                "search",
            ),
            (
                "telegram",
                "Telegram contacts, history, messaging, calls and control. Actions: contacts, history, send, call, control.",
                {
                    "contacts": (TelegramContacts(), "telegram_contacts"),
                    "contact_card": (ContactCard(), "contact_card"),
                    "history": (TelegramChatHistory(), "telegram_chat_history"),
                    "send": (TelegramSend(), "telegram_send"),
                    "call": (TelegramCall(), "telegram_call"),
                    "call_contact": (CallContact(), "call_contact"),
                    "end_call": (EndCall(), "end_call"),
                    "control": (TelegramControl(), "telegram_control"),
                },
                "send",
            ),
            (
                "media",
                "Media vault, processing, import, download, video download, send, voice synthesis, image generation and OCR. Actions: process, import, download, video, save, search, send, send_voice, generate_image, ocr.",
                {
                    "process": (MediaProcess(), "media_process"),
                    "import": (MediaImport(), "media_import"),
                    "download": (MediaDownload(), "media_download"),
                    "video": (VideoDownload(), "video_download"),
                    "inventory": (MediaInventory(), "media_inventory"),
                    "save": (MediaSave(), "media_save"),
                    "search": (MediaSearch(), "media_search"),
                    "send": (MediaSend(), "media_send"),
                    "send_voice": (VoiceSend(), "voice_send"),
                    "generate_image": (ImageGenerate(), "image_generate"),
                    "ocr": (ImageText(), "image_text"),
                },
                "search",
            ),
            (
                "time",
                "Current time in any timezone and elapsed time between dates. Actions: now, since.",
                {
                    "now": (TimeNow(), "time_now"),
                    "since": (TimeSince(), "time_since"),
                },
                "now",
            ),
            (
                "proactive",
                "Proactive loop control and timers. Actions: stop, wait, timer.",
                {
                    "stop": (ProactiveStop(), "proactive_stop"),
                    "wait": (ProactiveWait(), "proactive_wait"),
                    "timer": (AyaTimer(), "aya_timer"),
                },
                "wait",
            ),
        ],
    )
    # Extra legacy alias: time_fetch -> time(action="now")
    registry.register_alias("time_fetch", "time", defaults={"action": "now"})

    _REGISTERED_NAMES.update(registry.all())
    _REGISTERED_NAMES.update(registry.aliases())
    set_local_registry(registry)
    return registry


def load_tool_documentation() -> str:
    """Load all tool markdown docs for inclusion in the system prompt."""
    return _load_tool_docs()


_TOOL_SECTION_HEADING = re.compile(r"(?m)^# ([a-z0-9_]+)\s*$")


def filter_tool_documentation(docs: str, allowed: set[str] | None = None) -> str:
    """Keep tool protocol, concise descriptions, and parameters for allowed tools."""
    if not docs:
        return ""
    headings = list(_TOOL_SECTION_HEADING.finditer(docs))
    if not headings:
        return docs
    sections = [
        "Use a tool only when it materially helps. Emit one XML call, wait for its result, then continue:\n"
        '<tool name="tool_name">\n<args>{"key":"value"}</args>\n</tool>\n'
        "Use exact argument names below. Never claim an action succeeded unless tool result confirms it."
    ]
    for index, heading in enumerate(headings):
        if allowed is not None and heading.group(1) not in allowed:
            continue
        end = (
            headings[index + 1].start()
            if index + 1 < len(headings)
            else len(docs)
        )
        section = docs[heading.end() : end]
        next_subheading = re.search(r"(?m)^## ", section)
        description_end = next_subheading.start() if next_subheading else len(section)
        description = section[:description_end].strip()
        description = re.split(r"\n\s*\n", description, maxsplit=1)[0].strip()
        parameters_match = re.search(r"(?m)^## Parameters\s*\n", section)
        parameters = ""
        if parameters_match:
            parameter_start = parameters_match.end()
            parameter_tail = section[parameter_start:]
            parameter_end = re.search(r"(?m)^## |^---\s*$", parameter_tail)
            parameters = parameter_tail[
                : parameter_end.start() if parameter_end else len(parameter_tail)
            ].strip()
        elif heading.group(1) in {"time_fetch", "media_process"}:
            parameters = "See capability description above; call exact schema."
        parts = [f"## {heading.group(1)}"]
        if description:
            parts.append(description)
        if parameters:
            parts.extend(["Parameters:", parameters])
        sections.append("\n".join(parts))
    return "\n\n---\n\n".join(sections)


_TOOL_CALL_PATTERN = re.compile(
    r'<tool\s+name="([^"]+)"\s*>\s*<args>(.*?)</args>\s*</tool>'
    r'|<function=([A-Za-z0-9_]+)>\s*<args>(.*?)</args>\s*</function>'
    r'|<toolcall>\s*<function=([A-Za-z0-9_]+)>\s*<args>(.*?)</args>\s*</function>\s*</toolcall>',
    re.DOTALL | re.IGNORECASE,
)

# Fallback: <websearch><args><query>...</query><maxresults>5</maxresults></args></websearch>
_XML_TOOL_PATTERN = re.compile(
    r'<((?:call:)?[a-z_][a-z0-9_]*)>\s*<args>(.*?)</args>\s*</\1>',
    re.DOTALL | re.IGNORECASE,
)

# Gemini / Gemma native XML call wrappers:
# <action><call:web_fetch url="https://github.com/veyhq"/></action>
# <call:web_fetch>{"url": "https://github.com/veyhq"}</call:web_fetch>
# <call:web_fetch><url>https://github.com/veyhq</url></call:web_fetch>
_CALL_PAIRED_PATTERN = re.compile(
    r'<call:([a-z_][a-z0-9_]*)(?:\s+([^>]*?))?\s*>(.*?)</call:\1>',
    re.DOTALL | re.IGNORECASE,
)

_LOOKS_LIKE_TOOL_CALL_RE = re.compile(
    r'<(?:tool(?:\s+name=|call\b|_call\b|_name\b)|call:[a-z_][a-z0-9_]*'
    r'|function=[a-z0-9_]+|longcat_tool_call\b)'
    r'|<action>\s*<[a-z_:]',
    re.IGNORECASE,
)

# Malformed / flat XML tag style emitted by some models:
# <tool_name>web_fetch</tool_name><url>https://github.com/veyhq</url>
_FLAT_TOOL_NAME_PATTERN = re.compile(
    r'<tool_name>\s*([a-z_][a-z0-9_]*)\s*</tool_name>(.*)',
    re.DOTALL | re.IGNORECASE,
)

# A single self-closing or bare opening tag: <call_contact target="..."/>, <end_call/>
_BARE_TOOL_TAG_PATTERN = re.compile(
    r'<([a-z_][a-z0-9_]*)(?:\s+[^<>]*)?/?>',
    re.IGNORECASE,
)

# <call_contact>...</call_contact> with attributes and/or a JSON/XML body.
_BARE_PAIRED_TOOL_PATTERN = re.compile(
    r'<([a-z_][a-z0-9_]*)(?:\s+([^<>]*?))?\s*>(.*?)</\1>',
    re.DOTALL | re.IGNORECASE,
)

# Map common tool name variants to canonical names
_TOOL_NAME_MAP = {
    "websearch": "web_search",
    "web_search": "web_search",
    "webfetch": "web_fetch",
    "web_fetch": "web_fetch",
    "deepresearch": "deep_research",
    "deep_research": "deep_research",
    "agenttask": "agent_task",
    "agent_task": "agent_task",
    "harnesschat": "harness_chat",
    "harness_chat": "harness_chat",
    "browseruse": "browser_use",
    "browser_use": "browser_use",
    "mediaprocess": "media_process",
    "media_process": "media_process",
    "proactivestop": "proactive_stop",
    "proactive_stop": "proactive_stop",
    "telegramsend": "telegram_send",
    "telegram_send": "telegram_send",
    "telegramcontacts": "telegram_contacts",
    "telegram_contacts": "telegram_contacts",
    "contactcard": "contact_card",
    "contact_card": "contact_card",
    "telegramchathistory": "telegram_chat_history",
    "telegram_chat_history": "telegram_chat_history",
    "mediasave": "media_save",
    "media_save": "media_save",
    "mediasearch": "media_search",
    "media_search": "media_search",
    "mediasend": "media_send",
    "media_send": "media_send",
    "videodownload": "video_download",
    "video_download": "video_download",
    "ytdlp": "video_download",
    "yt_dlp": "video_download",
    "voicesend": "voice_send",
    "voice_send": "voice_send",
    "sendvoice": "voice_send",
    "send_voice": "voice_send",
    "imagegenerate": "image_generate",
    "image_generate": "image_generate",
    "generateimage": "image_generate",
    "generate_image": "image_generate",
    "telegramcall": "telegram_call",
    "telegram_call": "telegram_call",
    "callcontact": "call_contact",
    "call_contact": "call_contact",
    "endcall": "end_call",
    "end_call": "end_call",
    "hangupcall": "end_call",
    "hang_up": "end_call",
    "envlist": "env_list",
    "env_list": "env_list",
    "envread": "env_read",
    "env_read": "env_read",
    "envwrite": "env_write",
    "env_write": "env_write",
    "envdelete": "env_delete",
    "env_delete": "env_delete",
    "envexec": "env_exec",
    "env_exec": "env_exec",
    "httprequest": "http_request",
    "http_request": "http_request",
    "pythonexec": "python_exec",
    "python_exec": "python_exec",
    "gitstatus": "git_status",
    "git_status": "git_status",
    "gitdiff": "git_diff",
    "git_diff": "git_diff",
    "fileedit": "file_edit",
    "file_read": "file_read",
    "filecreate": "file_create",
    "filedelete": "file_delete",
    "workingmemoryread": "working_memory_read",
    "workingmemoryconsolidate": "working_memory_consolidate",
    "workingmemoryclear": "working_memory_clear",
    "diarycreatewrite": "diary_create_write",
    "diaryeditwrite": "diary_edit_write",
    "diarydelete": "diary_delete",
    "diaryread": "diary_read",
    "diarysearchsimilar": "diary_search_similar",
    "diaryresearch": "diary_research",
    "weatherfetch": "weather_fetch",
    "geofetch": "geo_fetch",
    "timefetch": "time_fetch",
}

_KNOWN_CANONICAL = set(_TOOL_NAME_MAP.values()) | set(_TOOL_NAME_MAP)

# Populated by build_registry(): every tool actually registered, so a new tool
# is parseable without hand-editing _TOOL_NAME_MAP.
_REGISTERED_NAMES: set[str] = set()


def registered_tool_names() -> set[str]:
    """Names of every tool registered so far (plus the static aliases)."""
    return _KNOWN_CANONICAL | _REGISTERED_NAMES


def _xml_args_to_dict(xml_content: str) -> dict[str, Any]:
    """Convert XML child elements to a dict. <query>hello</query> -> {"query": "hello"}"""
    result: dict[str, Any] = {}
    for m in re.finditer(r'<([a-z_]+)>(.*?)</\1>', xml_content, re.DOTALL | re.IGNORECASE):
        key = m.group(1).strip()
        val = m.group(2).strip()
        try:
            result[key] = json.loads(val)
        except json.JSONDecodeError:
            result[key] = val
    return result


_LONGCAT_TOOL_CALL_PATTERN = re.compile(
    r'<[a-z0-9_]*tool_call>\s*([a-z_][a-z0-9_]*)\s*(.*?)</[a-z0-9_]*tool_call>',
    re.DOTALL | re.IGNORECASE,
)
_LONGCAT_ARG_PAIR_PATTERN = re.compile(
    r'<[a-z0-9_]*arg_key>\s*(.*?)\s*</[a-z0-9_]*arg_key>\s*'
    r'<[a-z0-9_]*arg_value>(.*?)</[a-z0-9_]*arg_value>',
    re.DOTALL | re.IGNORECASE,
)


def _parse_attr_pairs(attr_text: str) -> dict[str, Any]:
    """Parse key=\"value\" / key='value' attributes from an XML tag."""
    attrs: dict[str, Any] = {}
    for attr in re.finditer(
        r"""([a-z_]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""",
        attr_text or "",
        re.IGNORECASE,
    ):
        value = attr.group(2) if attr.group(2) is not None else attr.group(3)
        attrs[attr.group(1).lower()] = value or ""
    return attrs


def _parse_args_body(body: str) -> dict[str, Any]:
    """Parse tool arguments from JSON, an <args> block, or child XML tags."""
    stripped = (body or "").strip()
    if not stripped:
        return {}
    args_match = re.search(r'<args>(.*?)</args>', stripped, re.DOTALL | re.IGNORECASE)
    if args_match:
        stripped = args_match.group(1).strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return _xml_args_to_dict(stripped)


def looks_like_tool_call(text: str) -> bool:
    """True when text contains unparsed XML tool-call wrappers or tags."""
    if not text:
        return False
    if _LOOKS_LIKE_TOOL_CALL_RE.search(text):
        return True
    # Bare tags for tools we actually expose: <call_contact target="..."/>,
    # <end_call/>. Without this a valid single-tag call is treated as chat text
    # and gets sent to the user verbatim.
    for match in _BARE_TOOL_TAG_PATTERN.finditer(text):
        raw_name = match.group(1).strip().lower()
        if _TOOL_NAME_MAP.get(raw_name, raw_name) in registered_tool_names():
            return True
    return False


def parse_tool_calls(text: str) -> list[dict[str, Any]] | None:
    """Parse XML tool calls from model output. Returns None if no tool calls found."""
    calls: list[dict[str, Any]] = []
    for match in _LONGCAT_TOOL_CALL_PATTERN.finditer(text):
        raw_name = match.group(1).strip().lower()
        canonical = _TOOL_NAME_MAP.get(raw_name, raw_name)
        body = match.group(2)
        args: dict[str, Any] = {}
        for k, v in _LONGCAT_ARG_PAIR_PATTERN.findall(body):
            key = k.strip()
            val = v.strip()
            try:
                args[key] = json.loads(val)
            except json.JSONDecodeError:
                args[key] = val
        calls.append({"name": canonical, "arguments": args})
    if calls:
        return calls

    for match in _TOOL_CALL_PATTERN.finditer(text):
        if match.group(1) is not None:
            name = match.group(1).strip().lower()
            args_str = match.group(2).strip()
        else:
            name = (match.group(3) or match.group(5) or "").strip().lower()
            args_str = (match.group(4) or match.group(6) or "").strip()
        if not name:
            continue
        try:
            args = json.loads(args_str)
        except json.JSONDecodeError:
            args = {"raw": args_str}
        calls.append({"name": name, "arguments": args})
    if calls:
        return calls

    # Fallback: <websearch><args>...</args></websearch> (or <call:web_fetch><args>...</args></call:web_fetch>)
    for match in _XML_TOOL_PATTERN.finditer(text):
        tag_name = match.group(1).strip().lower().removeprefix("call:")
        args_xml = match.group(2).strip()
        canonical = _TOOL_NAME_MAP.get(tag_name, tag_name)
        args = _parse_args_body(args_xml) if args_xml else {}
        calls.append({"name": canonical, "arguments": args})
    if calls:
        return calls

    # Paired <call:tool_name ...>...</call:tool_name> (JSON, child XML, or attributes)
    for match in _CALL_PAIRED_PATTERN.finditer(text):
        raw_name = match.group(1).strip().lower()
        canonical = _TOOL_NAME_MAP.get(raw_name, raw_name)
        if canonical not in registered_tool_names():
            continue
        args = _parse_attr_pairs(match.group(2) or "")
        body_args = _parse_args_body(match.group(3) or "")
        for key, value in body_args.items():
            args.setdefault(key, value)
        calls.append({"name": canonical, "arguments": args})
    if calls:
        return calls

    # Paired bare tag: <call_contact>{"target":"@x"}</call_contact>
    for match in _BARE_PAIRED_TOOL_PATTERN.finditer(text):
        raw_name = match.group(1).strip().lower()
        canonical = _TOOL_NAME_MAP.get(raw_name, raw_name)
        if canonical not in registered_tool_names():
            continue
        args = _parse_attr_pairs(match.group(2) or "")
        body_args = _parse_args_body(match.group(3) or "")
        for key, value in body_args.items():
            args.setdefault(key, value)
        calls.append({"name": canonical, "arguments": args})
    if calls:
        return calls

    # Flat <tool_name>web_fetch</tool_name><url>https://...</url>
    flat_match = _FLAT_TOOL_NAME_PATTERN.search(text)
    if flat_match:
        raw_name = flat_match.group(1).strip().lower()
        canonical = _TOOL_NAME_MAP.get(raw_name, raw_name)
        if canonical in registered_tool_names():
            tail = flat_match.group(2) or ""
            args = _parse_args_body(tail)
            calls.append({"name": canonical, "arguments": args})
            return calls

    # Inline shorthand: <media_send kind="sticker" query="cat" />, <skill name="morning"/>,
    # or Gemini/Gemma <call:web_fetch url="https://github.com/veyhq"/> (inside or outside <action>).
    # Attributes may contain any character except `>` — URLs have slashes, and
    # an attribute block that refuses `/` silently drops every browser call.
    for match in re.finditer(
        r'<(?:call:)?([a-z_][a-z0-9_]*)(?:\s+([^>]*?))?\s*/?>', text, re.IGNORECASE
    ):
        raw_name = match.group(1).strip().lower()
        canonical = _TOOL_NAME_MAP.get(raw_name, raw_name)
        if canonical not in registered_tool_names():
            continue
        attrs = _parse_attr_pairs(match.group(2) or "")
        calls.append({"name": canonical, "arguments": attrs})
    if calls:
        return calls

    fallback = re.findall(r'<(?:tool|function)\s+name="([^"]+)"', text, re.IGNORECASE)
    fallback2 = re.findall(r'<function=([A-Za-z0-9_]+)>', text, re.IGNORECASE)
    fallback = fallback or fallback2
    if fallback:
        return [{"name": name.strip().lower(), "arguments": {}} for name in fallback]
    
    args_pattern = re.findall(r'<args>(.*?)</args>', text, re.DOTALL | re.IGNORECASE)
    if args_pattern:
        try:
            args = json.loads(args_pattern[0])
            if isinstance(args, dict) and "text" in args:
                return [{"name": "diary_create_write", "arguments": args}]
        except json.JSONDecodeError:
            pass
    
    # Bare function calls: media_process(), tool_pack({"task": "..."}), media_process(kind="gif")
    for match in re.finditer(r"\b([a-z_][a-z0-9_]*)\s*\(([^()]*)\)", text, re.IGNORECASE):
        raw_name = match.group(1).strip().lower()
        canonical = _TOOL_NAME_MAP.get(raw_name, raw_name)
        if canonical not in registered_tool_names() and raw_name not in registered_tool_names():
            continue
        raw = match.group(2).strip()
        args: dict[str, Any] = {}
        if raw.startswith("{"):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    args = parsed
            except json.JSONDecodeError:
                pass
        elif raw:
            for key, value in re.findall(
                r'(\w+)\s*=\s*("[^"]*"|\'[^\']*\'|[^\s,]+)', raw
            ):
                args[key] = value.strip('"\'')
        calls.append({"name": canonical, "arguments": args})
    if calls:
        return calls

    return None


import json
