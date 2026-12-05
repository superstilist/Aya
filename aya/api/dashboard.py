"""Black-and-white CLI dashboard with command input.

There is no GUI parameter editor. Everything is done with short commands,
including pasting a Telegram login code into the running TDLib session.
"""

from __future__ import annotations

import asyncio
import json
import shlex
from typing import Any

from aya.env_config import get_router_settings, update_env_values
from aya.router_client import RouterClient, configure_router_client
from aya.telegram_bridge import is_remote_telegram, remote_request_async

_COMMANDS: list[tuple[str, str]] = [
    ("/help", "this list"),
    ("/status", "refresh the dashboard"),
    ("/model <id>", "set MODEL_KEY (9Router chat model)"),
    ("/endpoint <url>", "set ENDPOINT (9Router API base URL)"),
    ("/key <secret>", "set API_KEY (never displayed again)"),
    ("/embed <model>", "set EMBEDDING_MODEL (needs restart/rebuild)"),
    ("/qdrant <url>", "set QDRANT_URL (needs restart/rebuild)"),
    ("/mute [min]", "mute Telegram replies (default 60)"),
    ("/unmute", "resume Telegram replies"),
    ("/auto on|off", "auto-reply to incoming messages"),
    ("/proactive on|off", "proactive messages"),
    ("/groups on|off", "answer in groups"),
    ("/allow <id|@user>", "add to strict allowlist"),
    ("/deny <id|@user>", "remove from allowlist"),
    ("/allowlist", "show allowlist"),
    ("/tgcode <code>", "paste the Telegram login code here"),
    ("/tgpass <password>", "paste the Telegram 2FA password here"),
    ("/prompt", "show the current system prompt"),
    ("/prompt set <text>", "replace system prompt (saves core.md)"),
    ("/prompt reload", "reload all prompt files from disk"),
    ("/prompt file", "show the prompts directory"),
    ("/tool <task>", "delegate code/agentic work to Aya Harness"),
    ("/media <path>", "process a local image/audio/video/voice file"),
]

_HELP = "AVAILABLE COMMANDS\n" + "\n".join(
    f"  {name:<20} {description}" for name, description in _COMMANDS
)


async def _reload_router(app: Any) -> None:
    old = getattr(app.state, "router_client", None)
    client = RouterClient(get_router_settings())
    app.state.router_client = client
    app.state.model = client.model
    configure_router_client(client)
    if old is not None:
        await old.close()


def _on_off(value: str, current: bool) -> bool | None:
    lowered = value.strip().lower()
    if lowered in {"on", "true", "1", "yes"}:
        return True
    if lowered in {"off", "false", "0", "no"}:
        return False
    return None if not lowered else None


async def execute_command(app: Any, raw: str) -> str:
    """Execute one CLI command and return plain text output."""
    value = str(raw or "").strip()
    if not value:
        return ""
    try:
        parts = shlex.split(value)
    except ValueError:
        parts = value.split()  # raw text with apostrophes, e.g. /prompt set ...
    name = parts[0].lower()
    args = parts[1:]

    try:
        if name in {"/help", "help", "?"}:
            return _HELP

        if name in {"/status", "status"}:
            from aya.core.info import build_info, render_cli

            return render_cli(build_info(app))

        if name in {"/model", "/endpoint", "/key", "/embed", "/qdrant"}:
            if not args:
                return f"usage: {name} <value>"
            setting = {
                "/model": ("MODEL_KEY", "model"),
                "/endpoint": ("ENDPOINT", "endpoint"),
                "/key": ("API_KEY", "API key"),
                "/embed": ("EMBEDDING_MODEL", "embedding model"),
                "/qdrant": ("QDRANT_URL", "Qdrant URL"),
            }[name]
            update_env_values({setting[0]: " ".join(args)})
            if name in {"/model", "/endpoint", "/key"}:
                await _reload_router(app)
                return f"{setting[1]} updated and applied."
            return f"{setting[1]} saved in .env; restart or /memory/vector/rebuild to apply."

        if name == "/prompt":
            sub = args[0].lower() if args else ""
            current = str(getattr(app.state, "system_prompt", "") or "")
            if not sub:
                return current or "(system prompt is empty)"
            if sub == "file":
                from aya.api.prompt_helpers import _prompts_dir_path

                prompts_dir = _prompts_dir_path(app.state.config)
                return str(prompts_dir / "core.md") if prompts_dir else "prompts dir not found"
            if sub == "reload":
                from aya.api.prompt_helpers import _resolve_system_prompt

                app.state.system_prompt = _resolve_system_prompt(app.state.config)
                return f"system prompt reloaded ({len(app.state.system_prompt)} chars)."
            if sub == "set":
                text = value[len("/prompt set") :].strip()
                if not text:
                    return "usage: /prompt set <text>"
                app.state.system_prompt = text
                from aya.api.prompt_helpers import _prompts_dir_path

                prompts_dir = _prompts_dir_path(app.state.config)
                saved = False
                if prompts_dir is not None:
                    try:
                        (prompts_dir / "core.md").write_text(
                            text + "\n", encoding="utf-8"
                        )
                        saved = True
                    except OSError:
                        pass
                return (
                    f"system prompt replaced ({len(text)} chars)"
                    + (" and saved to core.md." if saved else " (in memory only).")
                )
            return "usage: /prompt | /prompt set <text> | /prompt reload | /prompt file"

        if name == "/tool":
            task = value[len("/tool") :].strip()
            if not task:
                return "usage: /tool <task>"
            from aya.harness_runner import run_agent_task

            result = await run_agent_task(task, timeout=180.0, source="dashboard")
            text = result.text.strip()
            return text or f"Harness returned no text (error: {result.error or 'none'})."

        if name == "/media":
            path = value[len("/media") :].strip().strip('"')
            from aya.media import latest_path, process

            if not path:
                recent = latest_path()
                if recent is None:
                    return "No recent media attachment. Usage: /media <path>"
                path = str(recent)
            data = await asyncio.to_thread(process, path)
            return json.dumps(data, ensure_ascii=False, indent=2)

        if name in {"/mute", "/unmute", "/auto", "/proactive", "/groups", "/allow", "/deny", "/allowlist", "/tgcode", "/tgpass"}:
            if is_remote_telegram():
                _, data = await remote_request_async(
                    "POST", "/internal/dashboard_command", payload={"command": value}
                )
                return str(data.get("output") or data.get("error") or "Telegram service unavailable.")

        control = getattr(app.state, "telegram_control", None)
        if name in {"/mute", "/unmute", "/auto", "/proactive", "/groups", "/allow", "/deny", "/allowlist"}:
            if control is None:
                return "Telegram control store is unavailable."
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
                if len(args) != 1 or args[0].lower() not in {
                    "on", "off", "true", "false", "1", "0", "yes", "no"
                }:
                    return f"usage: {name} on|off"
                enabled = _on_off(args[0], True)
                if name == "/auto":
                    control.set_auto_reply(bool(enabled))
                elif name == "/proactive":
                    control.set_proactive(bool(enabled))
                else:
                    control.set_allow_groups(bool(enabled))
                return f"{name[1:]} {'on' if enabled else 'off'}."
            if name in {"/allow", "/deny"}:
                if not args:
                    return f"usage: {name} <id|@user>"
                ref = " ".join(args)
                if name == "/allow":
                    added = control.add_allowed(ref)
                    return f"Allowed: {added}"
                return "Removed." if control.remove_allowed(ref) else "Not in allowlist."
            refs = control.snapshot().get("allowed_users") or []
            return "Allowlist: " + (", ".join(refs) if refs else "empty")

        if name in {"/tgcode", "/tgpass"}:
            if not args:
                return f"usage: {name} <value>"
            secret = " ".join(args)
            from aya.telegram.credentials import submit_login_code, submit_login_password

            try:
                if name == "/tgcode":
                    submit_login_code(secret)
                else:
                    submit_login_password(secret)
            except ValueError as exc:
                return str(exc)
            return "Submitted to TDLib. The value is not shown or stored."

        return f"unknown command: {name}. Type /help."
    except Exception as exc:  # noqa: BLE001
        return f"error: {exc}"


__all__ = ["execute_command"]
