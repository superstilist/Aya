"""`host_browser` — drive Aya's own real browser on the owner's PC.

`browser_use` runs headless Chromium inside the sandbox. That is fine for
reading pages, but it is a stranger: no logins, no cookies, and sites treat it
as a bot. `host_browser` talks to a small bridge running on the host
(`host_bridge.py`), which drives **Camoufox** — Aya's own Firefox build with
its own private profile — so she gets a real, visible browser window with her
own persistent logins and her own fingerprint.

`Camoufox` is deliberately *not* the owner's browser: it is a separate
executable with a separate profile directory, so the owner's Chrome/Edge
profile, tabs, history and cookies are never touched.

If the bridge is not running, the tool says so plainly instead of pretending.
"""

from __future__ import annotations

import base64
import json
import os
import time
from typing import Any

from aya.tools.runtime import LOGGER, Tool, ToolResult

_ACTIONS = {
    "status",
    "close",
    "open",
    "extract",
    "links",
    "html",
    "click",
    "type",
    "press",
    "scroll",
    "wait",
    "back",
    "forward",
    "reload",
    "screenshot",
}
_NEEDS_SELECTOR = {"click", "type"}
_NEEDS_TEXT = {"type"}
_MAX_IMAGE_BYTES = 8 * 1024 * 1024


def bridge_url() -> str:
    """Base URL of the host bridge, or '' when it is not configured."""
    raw = (
        os.environ.get("AYA_HOST_BRIDGE_URL", "").strip()
        or "http://host.docker.internal:9334"
    )
    return raw.rstrip("/")


def bridge_token() -> str:
    return os.environ.get("AYA_HOST_BRIDGE_TOKEN", "").strip()


class HostBrowser(Tool):
    name = "host_browser"
    description = (
        "Drive YOUR OWN real browser on the owner's PC: a Camoufox window "
        "(Firefox-based, separate profile and identity that belong to you, not "
        "the owner's Chrome). Unlike browser_use this is not a sandbox bot: it "
        "opens a visible window, logins and cookies persist between calls, and "
        "anti-bot systems see an ordinary Firefox. Actions: status, open (url), "
        "extract (text + links), links, html, click/type (selector), press (key), "
        "scroll (dy), wait (ms), back/forward/reload, screenshot (full_page), close. "
        "Use it when browser_use hits a bot wall, a CAPTCHA-free login is needed, "
        "or the owner should watch the browsing happen."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        action = str(arguments.get("action", "status")).strip().lower()
        if action not in _ACTIONS:
            return ToolResult(
                False,
                "",
                f"unsupported action: {action}; use one of "
                f"{', '.join(sorted(_ACTIONS))}",
            )

        selector = str(arguments.get("selector", "")).strip()
        if action in _NEEDS_SELECTOR and not selector:
            return ToolResult(False, "", f"selector is required for '{action}'")

        url = str(arguments.get("url", "")).strip()
        if url:
            import urllib.parse

            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                return ToolResult(False, "", "url must be absolute http(s)")

        payload: dict[str, Any] = {"action": action}
        for key in ("url", "selector", "text", "key", "dy", "ms", "full_page"):
            if key in arguments:
                payload[key] = arguments[key]

        import httpx

        base = bridge_url()
        headers = {"Content-Type": "application/json"}
        token = bridge_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            async with httpx.AsyncClient(timeout=90.0) as client:
                response = await client.post(
                    f"{base}/action",
                    json={"action": action, "arguments": payload},
                    headers=headers,
                )
        except httpx.ConnectError:
            return ToolResult(
                False,
                "",
                f"no host browser bridge at {base}. Start it on the owner's PC "
                "with `start_host_bridge.bat` (or `python host_bridge.py`), then "
                "use host_browser again; use browser_use for a sandbox page.",
            )
        except httpx.TimeoutException:
            return ToolResult(False, "", "host browser bridge timed out")
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", f"host browser bridge error: {exc}")

        if response.status_code == 401:
            return ToolResult(False, "", "host browser bridge rejected the token")
        try:
            data = response.json()
        except ValueError:
            return ToolResult(False, "", f"bridge returned non-JSON ({response.status_code})")
        if response.status_code >= 300 or not data.get("ok", True):
            return ToolResult(False, "", str(data.get("error") or f"HTTP {response.status_code}"))

        result: dict[str, Any] = {
            "action": action,
            "url": data.get("url", ""),
            "title": data.get("title", ""),
        }
        if action == "status":
            result["running"] = data.get("running")
            result["browser"] = data.get("browser", "")
            result["installed"] = data.get("installed")
            result["profile"] = data.get("profile", "")
            return ToolResult(True, json.dumps(result, ensure_ascii=False))

        text = str(data.get("text") or "")
        if text:
            result["text"] = text[:12000]
        links = data.get("links")
        if links:
            result["links"] = links[:60]
            result["link_count"] = len(links)

        if action == "screenshot":
            raw_b64 = str(data.get("png_base64") or "")
            if not raw_b64:
                result["screenshot_error"] = "bridge returned no image"
            else:
                saved = await _save_png(raw_b64, result)
                if saved:
                    result["media_id"], result["path"] = saved

        return ToolResult(True, json.dumps(result, ensure_ascii=False))


async def _save_png(raw_b64: str, payload: dict[str, Any]) -> tuple[str, str] | None:
    """Decode the bridge PNG and file it in the media vault."""
    import asyncio
    from pathlib import Path

    try:
        raw = base64.b64decode(raw_b64)
    except Exception as exc:  # noqa: BLE001
        payload["screenshot_error"] = f"bad base64: {exc}"[:200]
        return None
    if len(raw) > _MAX_IMAGE_BYTES:
        payload["screenshot_error"] = f"image too large ({len(raw)} bytes)"
        return None

    try:
        from aya.tools.runtime import _PROJECT_ROOT

        output = (
            _PROJECT_ROOT
            / "data"
            / "user_media"
            / f"host_browser_{int(time.time() * 1000)}.png"
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(Path(output).write_bytes, raw)

        from aya.media.vault import get_default_media_vault

        record = await asyncio.to_thread(
            get_default_media_vault().save_media,
            str(output),
            kind="image",
            caption=f"Host browser {payload.get('url', '')}"[:200],
            tags="host_browser screenshot",
        )
        return record.media_id, record.path
    except Exception as exc:  # noqa: BLE001
        LOGGER.error("host_browser screenshot save failed: %s", exc)
        payload["screenshot_error"] = str(exc)[:300]
        return None


HOST_BROWSER_TOOLS = (HostBrowser,)


def register_host_browser(registry: Any) -> int:
    for tool_type in HOST_BROWSER_TOOLS:
        registry.register(tool_type())
    return len(HOST_BROWSER_TOOLS)


__all__ = ["HOST_BROWSER_TOOLS", "HostBrowser", "bridge_token", "bridge_url", "register_host_browser"]
