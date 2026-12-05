"""System routes: status page, health, info, state, proactive poll."""

from __future__ import annotations

from aya.api.shared import (
    Any,
    FastAPI,
    JSONResponse,
    Request,
    build_info,
    time,
)
from aya.api.dashboard import execute_command


def register(app: FastAPI) -> None:
    @app.get("/")
    async def root() -> JSONResponse:
        """Pure JSON info endpoint; HTML dashboard lives in aya-client."""
        return JSONResponse(build_info(app))

    @app.post("/dashboard/command")
    async def dashboard_command(request: Request) -> JSONResponse:
        command = ""
        ctype = request.headers.get("content-type", "")
        if "application/json" in ctype:
            try:
                body = await request.json()
                command = str((body or {}).get("command", ""))
            except Exception:  # noqa: BLE001
                command = ""
        else:
            form = await request.form()
            command = str(form.get("command", ""))
        output = await execute_command(app, command)
        return JSONResponse({"output": output, "info": build_info(app)})

    @app.get("/health")
    async def health() -> dict[str, Any]:
        client = getattr(app.state, "router_client", None)
        router = client.status() if client else {}
        return {
            "status": "ok" if router.get("configured") else "degraded",
            "provider": router.get("name", "9router"),
            "model": router.get("model", ""),
            "version": getattr(app, "version", "0.2.0"),
        }

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        import httpx

        client = getattr(app.state, "router_client", None)
        model_router = getattr(app.state, "model_router", None)
        data: list[dict[str, Any]] = []
        seen: set[str] = set()
        if model_router is not None:
            for item in model_router.catalog():
                if item["id"] not in seen:
                    seen.add(item["id"])
                    data.append(item)
        if client is not None:
            base = client.settings.endpoint.rstrip("/")
            if base.endswith("/v1"):
                base += "/models"
            elif base.endswith("/v1/chat/completions"):
                base = base[: -len("/chat/completions")] + "/models"
            else:
                base += "/v1/models"
            try:
                async with httpx.AsyncClient(timeout=10.0) as http:
                    response = await http.get(
                        base,
                        headers={
                            "Authorization": f"Bearer {client.settings.api_key}"
                        }
                        if client.settings.api_key
                        else {}
                    )
                    if response.status_code < 400:
                        payload = response.json()
                        for item in payload.get("data") or []:
                            if isinstance(item, dict):
                                model_id = str(item.get("id") or "")
                                if model_id and model_id not in seen:
                                    seen.add(model_id)
                                    data.append(
                                        {
                                            "id": model_id,
                                            "object": "model",
                                            "owned_by": str(
                                                item.get("owned_by") or "9router"
                                            ),
                                        }
                                    )
            except Exception as exc:  # noqa: BLE001
                from aya.api.shared import LOGGER

                LOGGER.debug("Could not fetch remote model list: %s", exc)
        return {"object": "list", "data": data}

    @app.get("/proactive/poll")
    async def proactive_poll(request: Request) -> dict[str, Any]:
        channel = str(request.query_params.get("channel", "")).strip()
        all_messages = getattr(app.state, "proactive_messages", []) or []
        app.state.proactive_messages = []
        if channel:
            kept = [m for m in all_messages if m.get("channel") != channel]
            app.state.proactive_messages.extend(kept)
            all_messages = [m for m in all_messages if m.get("channel") == channel]
        return {"messages": all_messages}

    @app.post("/proactive/result")
    async def proactive_result(request: Request) -> dict[str, Any]:
        body = await request.json()
        if str(body.get("channel", "")) != "tg":
            return {"ok": False}
        try:
            chat_id = int(body.get("chat_id", 0))
        except (TypeError, ValueError):
            return {"ok": False}
        store = getattr(app.state, "telegram_chat_store", None)
        if not bool(body.get("success")):
            interval = max(
                1.0,
                float(
                    app.state.config.get_nested(
                        "telegram", "proactive_interval_seconds", default=120
                    )
                ),
            )
            if store is not None:
                store.note_proactive_failure(chat_id, time.time() + interval)
            else:
                from aya.telegram_bridge import is_remote_telegram, remote_request_async

                if is_remote_telegram():
                    await remote_request_async(
                        "POST",
                        "/internal/proactive_failure",
                        payload={"chat_id": chat_id, "retry_at": time.time() + interval},
                    )
        return {"ok": True}

    @app.get("/info")
    async def info() -> dict[str, Any]:
        return build_info(app)

    @app.get("/state")
    async def get_state() -> dict[str, Any]:
        from aya.core.state import StateManager

        return StateManager.get_instance().get().to_dict()

    @app.put("/state")
    async def update_state(request: Request) -> JSONResponse:
        from aya.core.state import StateManager

        body = await request.json()
        state_mgr = StateManager.get_instance()
        allowed = {"emotional_state", "physical_state"}
        updates = {k: v for k, v in body.items() if k in allowed}
        state_mgr.get().update(**updates)
        return JSONResponse(state_mgr.get().to_dict())
