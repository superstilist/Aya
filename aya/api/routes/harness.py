"""Harness permission callback and owner decision routes.

The harness calls ``POST /v1/harness/callback``; Aya verifies the HMAC,
applies the policy and answers. Owners may also decide from the dashboard via
``POST /v1/harness/permissions/{id}/decision``.
"""

from __future__ import annotations

import asyncio
import json
import logging

from aya.api.shared import Any, FastAPI, JSONResponse, Request
from aya.env_config import get_harness_settings
from aya.harness_judge import judge_permission
from aya.harness_permissions import (
    CAPABILITIES,
    PermissionBroker,
    PermissionPolicy,
    RateLimiter,
    ReplayGuard,
    get_permission_broker,
    prompt_text,
    verify_callback,
)
from aya.tools.runtime import get_telegram_client

LOGGER = logging.getLogger("aya.api.harness")

_replay = ReplayGuard()
_rate = RateLimiter()
_credentials_replay = ReplayGuard()
_credentials_rate = RateLimiter()


def register(app: FastAPI) -> None:
    @app.post("/v1/harness/callback")
    async def harness_callback(request: Request) -> JSONResponse:
        settings = get_harness_settings()
        secret = (
            getattr(request.app.state, "harness_callback_secret", "")
            or settings.callback_secret
        )
        previous = (
            getattr(request.app.state, "harness_callback_secret_previous", "")
            or settings.callback_secret_previous
        )
        body = await request.body()
        ok, reason = verify_callback(request.headers, body, secret, previous, _replay)
        if not ok:
            LOGGER.warning("harness callback rejected: %s", reason)
            return JSONResponse({"error": reason}, status_code=401)
        if not _rate.allow():
            LOGGER.warning("harness callback rate limited")
            return JSONResponse({"error": "rate limited"}, status_code=429)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse({"error": "invalid json"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "invalid payload"}, status_code=400)

        permission_id = str(payload.get("permission_id") or "").strip()
        run_id = str(payload.get("run_id") or "").strip()
        tool = str(payload.get("tool") or "").strip()
        capability = str(payload.get("capability") or "pc").strip().lower()
        reason_text = str(payload.get("reason") or "").strip()
        args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
        if not permission_id or not run_id or not tool:
            return JSONResponse(
                {"error": "permission_id, run_id and tool are required"},
                status_code=400,
            )
        if capability not in CAPABILITIES:
            capability = "pc"

        policy = PermissionPolicy(config=getattr(request.app.state, "config", None))
        automatic = policy.decide(capability, tool, args)
        if automatic.decision == "allow":
            LOGGER.info(
                "permission %s auto-allowed by %s", permission_id, automatic.source
            )
            return JSONResponse(
                {
                    "decision": "allow",
                    "scope": automatic.scope,
                    "source": automatic.source,
                }
            )
        if automatic.decision == "deny":
            LOGGER.info(
                "permission %s auto-denied by %s", permission_id, automatic.source
            )
            return JSONResponse(
                {"decision": "deny", "scope": "once", "source": automatic.source}
            )

        # Aya judges routine actions herself before disturbing the owner.
        if settings.model_judge:
            judgement = await judge_permission(
                capability,
                tool,
                reason_text,
                args,
                client=getattr(request.app.state, "router_client", None),
            )
            if judgement["decision"] == "allow":
                LOGGER.info(
                    "permission %s allowed by model (%s): %s",
                    permission_id,
                    judgement["scope"],
                    judgement["why"],
                )
                return JSONResponse(
                    {
                        "decision": "allow",
                        "scope": judgement["scope"],
                        "source": "model",
                        "why": judgement["why"],
                    }
                )

        broker = get_permission_broker()
        if broker is None:
            return JSONResponse(
                {"decision": "deny", "scope": "once", "source": "broker_unavailable"}
            )
        pending = broker.register(
            permission_id=permission_id,
            run_id=run_id,
            tool=tool,
            capability=capability,
            reason=reason_text,
            agent_id=str(payload.get("agent_id") or ""),
            task_id=str(payload.get("task_id") or ""),
            args=args,
            chat_id=_owner_chat_id(request),
        )
        notified = await _notify_owner(request, pending)
        if not notified:
            # No Telegram channel: the dashboard can still decide. Waiting is
            # conservative — nothing is approved, the timeout denies.
            LOGGER.warning(
                "permission %s has no Telegram prompt; waiting for a dashboard decision",
                permission_id,
            )
        resolved = await asyncio.to_thread(pending.wait, settings.permission_timeout)
        if not resolved:
            broker.forget(permission_id)
            LOGGER.warning("permission %s timed out", permission_id)
            return JSONResponse(
                {"decision": "deny", "scope": "once", "source": "timeout"}
            )
        if pending.decision == "allow" and pending.scope == "always":
            policy.remember(pending.decision, pending.scope, capability, tool, args)
        LOGGER.info(
            "permission %s decided by owner: %s/%s",
            permission_id,
            pending.decision,
            pending.scope,
        )
        return JSONResponse(
            {
                "decision": pending.decision,
                "scope": pending.scope,
                "source": "user",
            }
        )

    @app.get("/v1/harness/permissions/pending")
    async def pending_permissions(request: Request) -> JSONResponse:
        from aya.api.auth import require_auth

        if unauthorized := require_auth(request):
            return unauthorized
        broker = get_permission_broker()
        return JSONResponse(
            {"permissions": broker.list_pending() if broker else []}
        )

    @app.post("/v1/harness/permissions/{permission_id}/decision")
    async def decide_permission(request: Request, permission_id: str) -> JSONResponse:
        from aya.api.auth import require_auth

        if unauthorized := require_auth(request):
            return unauthorized
        try:
            payload = await request.json()
        except json.JSONDecodeError:
            return JSONResponse({"error": "invalid json"}, status_code=400)
        decision = str((payload or {}).get("decision") or "").strip().lower()
        scope = str((payload or {}).get("scope") or "once").strip().lower()
        if decision not in {"allow", "deny", "break"}:
            return JSONResponse({"error": "invalid decision"}, status_code=400)
        if scope not in {"once", "session", "always"}:
            return JSONResponse({"error": "invalid scope"}, status_code=400)
        broker = get_permission_broker()
        if broker is None or not broker.submit(permission_id, decision, scope):
            return JSONResponse(
                {"error": "permission is not pending"}, status_code=404
            )
        return JSONResponse({"ok": True, "permission_id": permission_id})

    @app.get("/v1/harness/grants")
    async def list_grants(request: Request) -> JSONResponse:
        from aya.api.auth import require_auth

        if unauthorized := require_auth(request):
            return unauthorized
        policy = PermissionPolicy(config=getattr(request.app.state, "config", None))
        return JSONResponse({"grants": policy.list_grants()})

    @app.post("/v1/harness/credentials")
    async def harness_credentials(request: Request) -> JSONResponse:
        """Stage 7 credential bridge: list references, proxy HTTP with a secret.

        The harness never receives raw values. Every call is HMAC-signed like a
        permission callback and must declare the ``credentials`` capability.
        """
        from aya.credentials import get_credential_vault

        settings = get_harness_settings()
        secret = (
            getattr(request.app.state, "harness_callback_secret", "")
            or settings.callback_secret
        )
        previous = (
            getattr(request.app.state, "harness_callback_secret_previous", "")
            or settings.callback_secret_previous
        )
        if not secret and not previous:
            return JSONResponse(
                {"error": "credentials bridge is disabled (callback secret is empty)"},
                status_code=503,
            )
        capability = request.headers.get("x-harness-capability", "").strip().lower()
        if capability and capability != "credentials":
            return JSONResponse(
                {"error": "x-harness-capability must be 'credentials'"},
                status_code=403,
            )
        body = await request.body()
        ok, reason = verify_callback(
            request.headers, body, secret, previous, _credentials_replay
        )
        if not ok:
            LOGGER.warning("credentials bridge rejected: %s", reason)
            return JSONResponse({"error": reason}, status_code=401)
        if not _credentials_rate.allow():
            return JSONResponse({"error": "rate limited"}, status_code=429)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse({"error": "invalid json"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "invalid payload"}, status_code=400)
        action = str(payload.get("action") or "").strip().lower()
        vault = get_credential_vault()
        if action == "list":
            return JSONResponse({"credentials": vault.list_safe()})
        if action != "proxy":
            return JSONResponse(
                {"error": "action must be 'list' or 'proxy'"}, status_code=400
            )
        credential_id = str(payload.get("credential") or "").strip()
        if not credential_id:
            return JSONResponse({"error": "credential is required"}, status_code=400)
        spec = {
            key: payload[key]
            for key in (
                "method",
                "url",
                "headers",
                "body",
                "json_body",
                "header_name",
                "prefix",
                "query_param",
            )
            if key in payload
        }
        run_id = str(payload.get("run_id") or "").strip()
        LOGGER.info(
            "credential proxy %s for run %s (%s %s)",
            credential_id,
            run_id or "-",
            str(spec.get("method") or "GET").upper(),
            str(spec.get("url") or "")[:200],
        )
        try:
            result = await vault.proxy(credential_id, spec)
        except KeyError:
            return JSONResponse(
                {"error": f"unknown credential '{credential_id}'"}, status_code=404
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001 - never echo the secret
            LOGGER.warning("credential proxy failed: %s", type(exc).__name__)
            return JSONResponse(
                {"error": "credential proxy request failed"}, status_code=502
            )
        return JSONResponse(result)


async def _notify_owner(request: Request, pending: Any) -> bool:
    """Ask the owner in Telegram. Returns False when there is no channel."""
    from aya.telegram_bridge import is_remote_telegram, remote_request_async

    if is_remote_telegram():
        status, data = await remote_request_async(
            "POST",
            "/internal/notify",
            payload={"text": prompt_text(pending)},
            timeout=35.0,
        )
        ok = status < 400 and bool(data.get("ok"))
        if ok and getattr(pending, "chat_id", 0) == 0 and data.get("chat_id"):
            try:
                pending.chat_id = int(data["chat_id"])
            except (TypeError, ValueError):
                pass
        return ok

    control = getattr(request.app.state, "telegram_control", None)
    client = get_telegram_client()
    chat_id = _owner_chat_id(request)
    if client is None or not chat_id:
        LOGGER.warning("no Telegram channel for permission %s", pending.permission_id)
        return False

    def send() -> bool:
        try:
            client.send_message(chat_id, prompt_text(pending), timeout=30.0)
            return True
        except Exception as exc:  # noqa: BLE001 - a failed prompt denies the action
            LOGGER.warning("permission prompt failed: %s", exc)
            return False

    return await asyncio.to_thread(send)


def _owner_chat_id(request: Request) -> int:
    control = getattr(request.app.state, "telegram_control", None)
    if control is None:
        return 0
    try:
        snapshot = control.snapshot()
    except Exception:  # noqa: BLE001 - a missing owner means "no channel"
        return 0
    try:
        return int(snapshot.get("owner_id") or 0)
    except (TypeError, ValueError):
        return 0


__all__ = ["register"]
