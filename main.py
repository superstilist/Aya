"""Aya launcher: local API server plus an optional Telegram user client.

The API starts immediately. Telegram authorization can block while TDLib
restores a session or waits for an interactive login code, so it runs in a
background thread and never delays HTTP readiness.
"""

import logging
import os
import threading

import uvicorn

from aya.api.app import create_app
from aya.api.instant_memory import instant_memory_messages
from aya.core.config import ConfigManager
from aya.telegram_bridge import is_remote_telegram, telegram_url


log = logging.getLogger("aya.main")


def start_telegram(cfg, api_url):
    tg = None

    try:
        from aya.telegram.autoreply import AutoResponder, make_brain_responder
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store
        from aya.telegram.login import connect_telegram

        telegram_cfg = cfg.get_nested("telegram", default={}) or {}
        if not bool(telegram_cfg.get("enabled", True)):
            log.info("Telegram disabled in config")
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
        # Register the call runtime before the loop starts so tools can reach it.
        responder._get_call_bridge()
        responder.start()

        log.info("Telegram started")
        return tg, responder

    except Exception:
        log.exception("Telegram failed to start")
        if tg:
            tg.close()
        return None, None


def main():
    logging.basicConfig(level=logging.INFO)

    cfg = ConfigManager()
    host = (
        os.environ.get("AYA_SERVER_HOST", "").strip()
        or cfg.get_nested("server", "host", default="127.0.0.1")
    )
    port = int(cfg.get_nested("server", "port", default=8081))

    api_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    api_url = f"http://{api_host}:{port}"

    app = create_app()
    telegram = {"client": None, "responder": None}

    if is_remote_telegram():
        log.info("Telegram managed remotely by %s", telegram_url())
        app.state.telegram_proactive_available = True
    else:
        def _start_telegram_when_ready() -> None:
            client, responder = start_telegram(cfg, api_url)
            telegram["client"] = client
            telegram["responder"] = responder
            from aya.tools.runtime import configure_telegram_client

            configure_telegram_client(client)
            if responder is not None:
                app.state.telegram_proactive_available = True

        worker = threading.Thread(
            target=_start_telegram_when_ready, name="aya-telegram-start", daemon=True
        )
        worker.start()

    try:
        uvicorn.run(app, host=host, port=port)
    finally:
        responder = telegram["responder"]
        client = telegram["client"]
        if responder:
            responder.stop()
        if client:
            client.close()
        if not is_remote_telegram():
            from aya.tools.runtime import configure_telegram_client

            configure_telegram_client(None)


if __name__ == "__main__":
    main()
