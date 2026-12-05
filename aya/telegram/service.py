"""Standalone ``aya-telegram`` service: TDLib user client + internal HTTP bridge."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import shlex
import threading
import time
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from aya.api.history import (
    _store_chat_items,
    other_chats_digest,
    telegram_history_messages,
)
from aya.api.instant_memory import clear_instant_memory, instant_memory_messages, render_instant_memory
from aya.api.prompt_helpers import (
    _TELEGRAM_CHAT_STYLE_PATH,
    _active_call_context,
    _recent_calls_context,
    _relationship_context,
)
from aya.core.config import ConfigManager
from aya.telegram.alias_learning import observe_request
from aya.telegram.autoreply import AutoResponder, make_brain_responder
from aya.telegram.chat_store import get_default_chat_store
from aya.telegram.control import get_default_control_store
from aya.telegram.credentials import submit_login_code, submit_login_password
from aya.telegram.login import connect_telegram
from aya.tools.runtime import (
    _learn_successful_call_target,
    _resolve_telegram_target,
    build_registry,
    configure_telegram_client,
    configure_telegram_outbox,
    get_telegram_client,
    telegram_control_context,
)

LOGGER = logging.getLogger("aya.telegram.service")


def _expected_token() -> str:
    return (
        os.environ.get("AYA_TELEGRAM_TOKEN", "").strip()
        or os.environ.get("API_KEY", "").strip()
        or os.environ.get("NINEROUTER_API_KEY", "").strip()
    )


def _check_auth(request: Request) -> JSONResponse | None:
    expected = _expected_token()
    if not expected:
        return None
    supplied = request.headers.get("authorization", "")
    if secrets.compare_digest(supplied, f"Bearer {expected}"):
        return None
    return JSONResponse({"error": "Unauthorized"}, status_code=401)


def _api_url() -> str:
    return (os.environ.get("AYA_API_URL") or "http://127.0.0.1:8081").strip().rstrip("/")


def _on_off(value: str) -> bool | None:
    lowered = value.strip().lower()
    if lowered in {"on", "true", "1", "yes"}:
        return True
    if lowered in {"off", "false", "0", "no"}:
        return False
    return None


def _execute_telegram_command(app: FastAPI, raw: str) -> str:
    value = str(raw or "").strip()
    if not value:
        return ""
    try:
        parts = shlex.split(value)
    except ValueError:
        parts = value.split()
    name = parts[0].lower()
    args = parts[1:]

    if name in {"/tgcode", "/tgpass"}:
        if not args:
            return f"usage: {name} <value>"
        secret = " ".join(args)
        try:
            if name == "/tgcode":
                submit_login_code(secret)
            else:
                submit_login_password(secret)
        except ValueError as exc:
            return str(exc)
        return "Submitted to TDLib. The value is not shown or stored."

    control = app.state.telegram_control
    if name == "/mute":
        try:
            minutes = float(args[0]) if args else 60.0
        except ValueError:
            return "usage: /mute [minutes]"
        until = control.mute(minutes)
        return f"Muted until {int(until)}."
    if name == "/unmute":
        control.unmute()
        return "Replies resumed."
    if name in {"/auto", "/proactive", "/groups"}:
        enabled = _on_off(args[0]) if len(args) == 1 else None
        if enabled is None:
            return f"usage: {name} on|off"
        if name == "/auto":
            control.set_auto_reply(enabled)
        elif name == "/proactive":
            control.set_proactive(enabled)
        else:
            control.set_allow_groups(enabled)
        return f"{name[1:]} {'on' if enabled else 'off'}."
    if name in {"/allow", "/deny"}:
        if not args:
            return f"usage: {name} <id|@user>"
        ref = " ".join(args)
        if name == "/allow":
            return f"Allowed: {control.add_allowed(ref)}"
        return "Removed." if control.remove_allowed(ref) else "Not in allowlist."
    if name == "/allowlist":
        refs = control.snapshot().get("allowed_users") or []
        return "Allowlist: " + (", ".join(refs) if refs else "empty")
    return f"unknown telegram command: {name}"


def _start_tdlib(cfg: ConfigManager, api_url: str) -> tuple[Any, Any]:
    tg = None
    try:
        telegram_cfg = cfg.get_nested("telegram", default={}) or {}
        if not bool(telegram_cfg.get("enabled", True)):
            LOGGER.info("Telegram disabled in config")
            return None, None
        tg = connect_telegram()
        if not tg:
            return None, None

        settings = {
            "respond_in_groups": bool(telegram_cfg.get("allow_groups", False)),
            "proactive_interval_seconds": float(
                telegram_cfg.get("proactive_interval_seconds", 120)
            ),
            "proactive_min_gap_minutes": float(
                telegram_cfg.get("proactive_min_gap_minutes", 90)
            ),
            "proactive_global_gap_seconds": float(
                telegram_cfg.get("proactive_global_gap_seconds", 60)
            ),
            "reaction_replies": bool(telegram_cfg.get("reaction_replies", True)),
            "reaction_reply_gap_seconds": float(
                telegram_cfg.get("reaction_reply_gap_seconds", 90)
            ),
        }
        responder = AutoResponder(
            tg,
            make_brain_responder(
                api_url,
                history_provider=lambda chat_id: instant_memory_messages(
                    get_default_chat_store(), chat_id, config_mgr=cfg, save=True
                ),
            ),
            my_id=tg.get_me().id,
            api_url=api_url,
            proactive_poll_url=f"{api_url}/proactive/poll?channel=tg",
            proactive_result_url=f"{api_url}/proactive/result",
            chat_store=get_default_chat_store(),
            control=get_default_control_store(cfg),
            **settings,
        )
        responder._get_call_bridge()
        responder.start()
        LOGGER.info("aya-telegram started (api_url=%s)", api_url)
        return tg, responder
    except Exception:
        LOGGER.exception("Telegram failed to start")
        if tg:
            tg.close()
        return None, None


def create_app(*, start_worker: bool = True) -> FastAPI:
    cfg = ConfigManager()
    runtime = {"client": None, "responder": None}

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        if start_worker:
            api_url = _api_url()

            def _boot() -> None:
                client, responder = _start_tdlib(cfg, api_url)
                runtime["client"] = client
                runtime["responder"] = responder
                application.state.td_client = client
                application.state.responder = responder
                configure_telegram_client(client)
                if responder is not None:
                    configure_telegram_outbox(responder.enqueue_outbox)

            threading.Thread(
                target=_boot, name="aya-telegram-boot", daemon=True
            ).start()
        try:
            yield
        finally:
            if runtime["responder"] is not None:
                runtime["responder"].stop()
            if runtime["client"] is not None:
                runtime["client"].close()
            configure_telegram_client(None)
            configure_telegram_outbox(None)

    app = FastAPI(title="Aya Telegram", version="0.2.0", lifespan=lifespan)
    app.state.config = cfg
    app.state.telegram_chat_store = get_default_chat_store()
    app.state.telegram_control = get_default_control_store(cfg)
    app.state.tool_registry = build_registry()
    app.state.td_client = None
    app.state.responder = None

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "aya-telegram",
            "connected": get_telegram_client() is not None,
            "responder_active": app.state.responder is not None,
        }

    @app.get("/internal/status")
    async def internal_status(request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        control = app.state.telegram_control
        snap = control.snapshot()
        return JSONResponse(
            {
                "connected": get_telegram_client() is not None,
                "owner_id": int(snap.get("owner_id") or 0),
                "muted": bool(control.is_muted()),
                "sleeping": bool(
                    callable(getattr(control, "is_sleeping", None))
                    and control.is_sleeping()
                ),
                "proactive_enabled": bool(control.proactive_enabled(True)),
                "control": snap,
            }
        )

    @app.post("/internal/dashboard_command")
    async def internal_dashboard_command(request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        body = await request.json()
        cmd = str((body or {}).get("command") or "")
        return JSONResponse({"output": _execute_telegram_command(app, cmd)})

    @app.post("/internal/tool")
    async def internal_tool(request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        body = await request.json()
        name = str((body or {}).get("name") or "").strip()
        arguments = (body or {}).get("arguments") or {}
        context = (body or {}).get("context") or {}
        if not name:
            return JSONResponse({"success": False, "output": "", "error": "name is required"}, status_code=400)
        ctx = dict(context) if isinstance(context, dict) else {}
        ctx["_local"] = True
        with telegram_control_context(**ctx):
            result = await app.state.tool_registry.execute(name, arguments)
        return JSONResponse(
            {"success": result.success, "output": result.output, "error": result.error}
        )

    @app.post("/internal/notify")
    async def internal_notify(request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        body = await request.json()
        text = str((body or {}).get("text") or "").strip()
        control = app.state.telegram_control
        owner_id = int(control.snapshot().get("owner_id") or 0)
        client = get_telegram_client()
        if client is None or not owner_id or not text:
            return JSONResponse({"ok": False, "chat_id": owner_id})
        try:
            await asyncio.to_thread(client.send_message, owner_id, text, timeout=30.0)
            return JSONResponse({"ok": True, "chat_id": owner_id})
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("notify owner failed: %s", exc)
            return JSONResponse({"ok": False, "chat_id": owner_id, "error": str(exc)})

    @app.post("/internal/send_direct")
    async def internal_send_direct(request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        body = await request.json()
        client = get_telegram_client()
        if client is None:
            return JSONResponse({"error": "telegram is not connected"}, status_code=503)
        text = str((body or {}).get("text") or "").strip()
        chat_id = (body or {}).get("chat_id")
        if not text:
            return JSONResponse({"error": "text is required"}, status_code=400)
        if chat_id in (None, "", 0):
            return JSONResponse({"error": "chat_id is required"}, status_code=400)
        await client.send_text(int(chat_id), text)
        return JSONResponse({"ok": True})

    @app.post("/internal/proactive_failure")
    async def internal_proactive_failure(request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        body = await request.json()
        chat_id = int((body or {}).get("chat_id") or 0)
        retry_at = float((body or {}).get("retry_at") or (time.time() + 120.0))
        app.state.telegram_chat_store.note_proactive_failure(chat_id, retry_at)
        return JSONResponse({"ok": True})

    @app.post("/internal/observe")
    async def internal_observe(request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        body = await request.json()
        chat_id = int((body or {}).get("chat_id") or 0)
        text = str((body or {}).get("text") or "")
        if not chat_id:
            return JSONResponse({"reference_id": ""})
        ref = observe_request(chat_id, text) or {}
        return JSONResponse({"reference_id": str(ref.get("reference_id") or "")})

    @app.post("/internal/learn_call")
    async def internal_learn_call(request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        body = await request.json()
        chat_id = int((body or {}).get("chat_id") or 0)
        target = str((body or {}).get("target") or "")
        reference_id = str((body or {}).get("reference_id") or "")
        with telegram_control_context(chat_id=chat_id, is_owner=True):
            _learn_successful_call_target(
                target,
                chat_id,
                app.state.telegram_chat_store,
                reference_id=reference_id,
            )
        return JSONResponse({"ok": True})

    @app.get("/internal/context/{chat_id}")
    async def internal_context(chat_id: int, request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        control = app.state.telegram_control
        store = app.state.telegram_chat_store
        context_id = f"telegram:{chat_id}"
        try:
            style = _TELEGRAM_CHAT_STYLE_PATH.read_text(encoding="utf-8").strip()
        except OSError:
            style = "Reply in concise plain text without Markdown."
        return JSONResponse(
            {
                "chat_id": chat_id,
                "is_owner": bool(control.is_owner(chat_id)),
                "style_prompt": style,
                "active_calls": _active_call_context(context_id),
                "recent_calls": _recent_calls_context(context_id),
                "relationship_context": _relationship_context(app, context_id),
                "other_chats": other_chats_digest(app, chat_id),
                "history_items": _store_chat_items(store, chat_id),
            }
        )

    @app.get("/internal/instant_messages/{chat_id}")
    async def internal_instant_messages(chat_id: int, request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        save = str(request.query_params.get("save", "0")).lower() in {"1", "true", "yes"}
        msgs = instant_memory_messages(
            app.state.telegram_chat_store,
            chat_id,
            config_mgr=app.state.config,
            save=save,
        )
        return JSONResponse({"messages": msgs})

    @app.get("/internal/instant")
    async def internal_get_instant(request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        store = app.state.telegram_chat_store
        control = app.state.telegram_control
        owner_id = int(control.snapshot().get("owner_id", 0) or 0)
        target = str(request.query_params.get("target", "owner") or "owner").strip()
        chat_id, error = _resolve_telegram_target(target, owner_id, store, control)
        if error:
            return JSONResponse({"error": error}, status_code=404)
        save = str(request.query_params.get("save", "1")).lower() in {"1", "true", "yes", "on"}
        return JSONResponse(
            render_instant_memory(
                store,
                int(chat_id or 0),
                config_mgr=app.state.config,
                save=save,
            )
        )

    @app.delete("/internal/instant")
    async def internal_delete_instant(request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        store = app.state.telegram_chat_store
        control = app.state.telegram_control
        owner_id = int(control.snapshot().get("owner_id", 0) or 0)
        target = str(request.query_params.get("target", "owner") or "owner").strip()
        chat_id, error = _resolve_telegram_target(target, owner_id, store, control)
        if error:
            return JSONResponse({"error": error}, status_code=404)
        return JSONResponse(
            {"ok": clear_instant_memory(int(chat_id or 0)), "chat_id": int(chat_id or 0)}
        )

    @app.get("/internal/proactive_candidates")
    async def internal_proactive_candidates(request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        control = app.state.telegram_control
        store = app.state.telegram_chat_store
        cfg_tg = app.state.config.get_nested("telegram", default={}) or {}
        default_enabled = bool(cfg_tg.get("proactive_enabled", False))
        snap = control.snapshot()
        chats: list[dict[str, Any]] = []
        for chat in store.list_private_chats():
            chat_id = int(chat.get("chat_id", 0) or 0)
            if not chat_id or chat_id == 777000 or chat.get("type") != "private":
                continue
            if not control.is_owner(chat_id):
                peer_uid = int(chat.get("user_id") or chat_id)
                peer_uname = str(chat.get("username") or "")
                allowed_fn = getattr(control, "is_allowed", None)
                if callable(allowed_fn) and not allowed_fn(peer_uid, peer_uname):
                    continue
            chats.append(chat)
        return JSONResponse(
            {
                "muted": bool(control.is_muted()),
                "sleeping": bool(
                    callable(getattr(control, "is_sleeping", None))
                    and control.is_sleeping()
                ),
                "proactive_enabled": bool(control.proactive_enabled(default_enabled)),
                "owner_id": int(snap.get("owner_id") or 0),
                "chats": chats,
            }
        )

    @app.post("/internal/proactive_attempt")
    async def internal_proactive_attempt(request: Request) -> JSONResponse:
        if denied := _check_auth(request):
            return denied
        body = await request.json()
        chat_id = int((body or {}).get("chat_id") or 0)
        ts = float((body or {}).get("timestamp") or time.time())
        app.state.telegram_chat_store.note_proactive_attempt(chat_id, timestamp=ts)
        return JSONResponse({"ok": True})

    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    host = os.environ.get("AYA_TELEGRAM_HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.environ.get("AYA_TELEGRAM_PORT", "8083") or "8083")
    uvicorn.run(create_app(), host=host, port=port)


if __name__ == "__main__":
    main()
