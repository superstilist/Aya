"""Status/info aggregation for Aya (single 9Router provider)."""

from __future__ import annotations

import time
from typing import Any


def build_info(app: Any) -> dict[str, Any]:
    """Collect system info from the running FastAPI app state."""
    client = getattr(app.state, "router_client", None)
    router = client.status() if client else {}
    config = getattr(app.state, "config", None)
    diary = getattr(app.state, "diary_engine", None)

    routes: dict[str, list[str]] = {}
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if not path:
            continue
        routes.setdefault(path, [])
        if methods:
            routes[path].extend(m for m in methods if m not in {"HEAD", "OPTIONS"})
    routes = {path: sorted(set(methods)) for path, methods in routes.items()}

    return {
        "name": "Aya",
        "version": getattr(app, "version", "0.2.0"),
        "status": "ok" if router.get("configured") else "degraded",
        "uptime_seconds": max(
            0, int(time.time() - getattr(app.state, "started_at", time.time()))
        ),
        "server": {
            "host": config.get_nested("server", "host", default="127.0.0.1") if config else "127.0.0.1",
            "port": int(config.get_nested("server", "port", default=8081)) if config else 8081,
            "routes": routes,
        },
        "inference": {
            "provider": router.get("name", "9router"),
            "model": router.get("model", ""),
        },
        "providers": [router] if router else [],
        "components": {
            "diary": diary is not None,
            "vector_backend": str(
                getattr(getattr(diary, "index", None), "backend", "")
            ),
            "system_prompt": bool(getattr(app.state, "system_prompt", "")),
        },
    }


def render_cli(info: dict[str, Any]) -> str:
    """Render the info payload as a plain ASCII, black-and-white CLI view."""
    lines: list[str] = []
    width = 58
    box = "=" * width
    thin = "-" * width

    lines.append(box)
    lines.append(f"  {info['name']}  v{info['version']}   [{info['status'].upper()}]")
    lines.append(f"  uptime: {_fmt_uptime(info['uptime_seconds'])}")
    lines.append(box)

    server = info.get("server", {})
    lines.extend(["", "SERVER", thin])
    lines.append(f"  host    : {server.get('host')}")
    lines.append(f"  port    : {server.get('port')}")

    inference = info.get("inference", {}) or {}
    lines.extend(["", "INFERENCE", thin])
    lines.append(f"  provider : {inference.get('provider') or 'none'}")
    lines.append(f"  model    : {inference.get('model') or 'none'}")

    providers = info.get("providers", []) or []
    lines.extend(["", f"PROVIDERS ({len(providers)})", thin])
    if not providers:
        lines.append("  (none configured)")
    for provider in providers:
        lines.append(f"  [{provider.get('name')}] native 9Router API")
        lines.append(f"      {provider.get('endpoint', '')}")
        lines.append(f"      model: {provider.get('model', '')}")

    components = info.get("components", {}) or {}
    lines.extend(["", "MEMORY", thin])
    lines.append(f"  diary memory  : {'available' if components.get('diary') else 'unavailable'}")
    lines.append(f"  system prompt : {'set' if components.get('system_prompt') else 'unset'}")
    lines.append("")
    lines.append(box)
    return "\n".join(lines)


def _fmt_uptime(seconds: int) -> str:
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m {seconds}s"
    if hours:
        return f"{hours}h {minutes}m {seconds}s"
    return f"{minutes}m {seconds}s"
