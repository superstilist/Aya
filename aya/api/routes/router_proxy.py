"""Reverse proxy for the 9Router dashboard.

The dashboard is served by the containerized 9Router instance.  Aya exposes it
at ``/router`` so the GUI can be opened on Aya's own port:

    http://localhost:8081/router

9Router assets and API endpoints use absolute paths (``/_next``, ``/api``,
``/dashboard``), so those paths are proxied too.  The dashboard's own login
cookie is forwarded unchanged, so signing in through ``/router`` works.
"""

from __future__ import annotations

import logging
import os
from contextlib import suppress

import httpx
from starlette.background import BackgroundTask

from aya.api.shared import FastAPI, JSONResponse, Request, StreamingResponse

LOGGER = logging.getLogger("aya.router_proxy")

_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
_PAGE_METHODS = ["GET", "HEAD"]

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}

_REQUEST_HEADERS_TO_DROP = _HOP_BY_HOP | {"host", "content-length"}


def _router_base() -> str:
    """Return the 9Router origin, deriving it from ENDPOINT when needed."""
    explicit = os.environ.get("NINEROUTER_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    endpoint = os.environ.get("ENDPOINT", "").strip().rstrip("/")
    for suffix in ("/v1/chat/completions", "/chat/completions", "/v1"):
        if endpoint.endswith(suffix):
            endpoint = endpoint[: -len(suffix)]
            break
    return endpoint or "http://127.0.0.1:20128"


def _strip_prefix(path: str) -> str:
    """Map an Aya-facing path to the path 9Router should receive."""
    if path in {"/router", "/router/"}:
        return "/dashboard"
    if path.startswith("/router/"):
        return path[len("/router") :]
    return path


def _rewrite_location(location: str) -> str:
    """Keep dashboard redirects inside the /router prefix."""
    value = (location or "").strip()
    if not value.startswith("/") or value.startswith("//"):
        return location
    if value == "/router" or value.startswith("/router/"):
        return location
    return "/router" + value


def _forward_headers(request: Request) -> dict[str, str]:
    """Copy browser headers so the dashboard's cookie stays authenticated."""
    headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower() not in _REQUEST_HEADERS_TO_DROP
    }
    if "host" in request.headers:
        headers["x-forwarded-host"] = request.headers["host"]
    headers["x-forwarded-proto"] = request.url.scheme
    return headers


def _response_headers(upstream: httpx.Response) -> tuple[dict[str, str], list[str]]:
    """Filter hop-by-hop headers and collect cookies separately."""
    headers: dict[str, str] = {}
    cookies: list[str] = []
    for key, value in upstream.headers.items():
        lowered = key.lower()
        if lowered in _HOP_BY_HOP:
            continue
        if lowered == "set-cookie":
            cookies.append(value)
            continue
        if lowered == "location":
            headers[key] = _rewrite_location(value)
            continue
        headers[key] = value
    return headers, cookies


async def _close(upstream: httpx.Response, client: httpx.AsyncClient) -> None:
    with suppress(Exception):
        await upstream.aclose()
    with suppress(Exception):
        await client.aclose()


async def _proxy(request: Request):
    base = _router_base()
    target = base + _strip_prefix(request.url.path)
    if request.url.query:
        target = f"{target}?{request.url.query}"

    body = await request.body()
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=None, write=60.0, pool=10.0),
        follow_redirects=False,
    )
    try:
        upstream_request = client.build_request(
            request.method,
            target,
            headers=_forward_headers(request),
            content=body,
        )
        upstream = await client.send(upstream_request, stream=True)
    except Exception as exc:  # noqa: BLE001 - surface a readable proxy error
        await client.aclose()
        LOGGER.warning("9Router proxy failed for %s: %s", target, exc)
        return JSONResponse(
            {"error": f"9Router proxy failed: {exc}"}, status_code=502
        )

    headers, cookies = _response_headers(upstream)
    response = StreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        headers=headers,
        background=BackgroundTask(_close, upstream, client),
    )
    for cookie in cookies:
        response.raw_headers.append((b"set-cookie", cookie.encode("latin-1")))
    return response


async def _proxy_endpoint(request: Request):
    return await _proxy(request)


def register(app: FastAPI) -> None:
    """Register the dashboard proxy. Must run before the catch-all route."""
    app.add_api_route(
        "/router", _proxy_endpoint, methods=_METHODS, include_in_schema=False
    )
    app.add_api_route(
        "/router/{path:path}",
        _proxy_endpoint,
        methods=_METHODS,
        include_in_schema=False,
    )

    # Absolute asset and API paths used by the Next.js dashboard.
    for route in (
        "/_next/{path:path}",
        "/icons/{path:path}",
        "/i18n/{path:path}",
        "/providers/{path:path}",
        "/api/{path:path}",
    ):
        app.add_api_route(
            route, _proxy_endpoint, methods=_METHODS, include_in_schema=False
        )

    for route in (
        "/dashboard",
        "/dashboard/{path:path}",
        "/login",
        "/landing",
        "/providers",
        "/combos",
        "/usage",
        "/favicon.ico",
        "/favicon.svg",
        "/manifest.webmanifest",
        "/sw.js",
        "/robots.txt",
        "/file.svg",
        "/globe.svg",
        "/next.svg",
        "/vercel.svg",
        "/window.svg",
    ):
        app.add_api_route(
            route, _proxy_endpoint, methods=_PAGE_METHODS, include_in_schema=False
        )


__all__ = ["register"]
