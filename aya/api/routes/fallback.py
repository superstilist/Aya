"""Catch-all short-id model route (registered last)."""

from __future__ import annotations

from aya.api.shared import FastAPI, JSONResponse


def register(app: FastAPI) -> None:
    @app.get("/{short_id}/{model_name:path}")
    async def call_model(short_id: str, model_name: str) -> JSONResponse:
        client = getattr(app.state, "router_client", None)
        if client is None:
            return JSONResponse({"error": "9Router not configured"}, status_code=503)
        result = await client.chat(
            [{"role": "user", "content": model_name}], max_tokens=8
        )
        return JSONResponse(result, status_code=result.get("status", 200))
