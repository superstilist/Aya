"""Harness permission callbacks: verification, policy, dialogue.

Aya is the only approver. The harness signs a callback; Aya verifies the
HMAC, applies the owner policy (exact memory > config > ask) and answers. When
the policy says ``ask``, the owner is prompted in Telegram and their reply
decides. Nothing here can approve on the harness's behalf.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("aya.harness.permissions")

_DATA_DIR = Path(__file__).resolve().parents[1] / "data"
GRANTS_PATH = _DATA_DIR / "harness_permission_grants.json"

CALLBACK_TTL_SECONDS = 300
DEFAULT_RATE_PER_MINUTE = 30

CAPABILITIES = {
    "pc",
    "fs.write",
    "shell",
    "sandbox",
    "git.write",
    "git.destructive",
    "credentials",
    "network",
}
DECISIONS = {"allow", "deny", "break"}
SCOPES = {"once", "session", "always"}

# Exact-match phrases only: a normal sentence never decides a permission.
DECISION_PHRASES: dict[str, tuple[str, str]] = {
    "дозволити раз": ("allow", "once"),
    "дозволити один раз": ("allow", "once"),
    "дозволити 1 раз": ("allow", "once"),
    "дозволити": ("allow", "once"),
    "дозвіл раз": ("allow", "once"),
    "дозволити на сесію": ("allow", "session"),
    "дозволити сесію": ("allow", "session"),
    "дозволити на сессию": ("allow", "session"),
    "дозволити завжди": ("allow", "always"),
    "дозволити назавжди": ("allow", "always"),
    "завжди": ("allow", "always"),
    "заборонити": ("deny", "once"),
    "заборонити завжди": ("deny", "always"),
    "відхилити": ("deny", "once"),
    "відмовити": ("deny", "once"),
    "стоп": ("break", "once"),
    "зупинити": ("break", "once"),
    "перервати": ("break", "once"),
    "allow": ("allow", "once"),
    "allow once": ("allow", "once"),
    "allow session": ("allow", "session"),
    "allow always": ("allow", "always"),
    "yes": ("allow", "once"),
    "ok": ("allow", "once"),
    "okay": ("allow", "once"),
    "ок": ("allow", "once"),
    "окей": ("allow", "once"),
    "можна": ("allow", "once"),
    "да": ("allow", "once"),
    "давай": ("allow", "once"),
    "sure": ("allow", "once"),
    "fine": ("allow", "once"),
    "deny": ("deny", "once"),
    "deny always": ("deny", "always"),
    "no": ("deny", "once"),
    "reject": ("deny", "once"),
    "break": ("break", "once"),
    "stop": ("break", "once"),
}


def parse_decision_text(text: str) -> tuple[str, str] | None:
    """Map an owner reply to ``(decision, scope)``; ``None`` if not a phrase."""
    normalized = (text or "").strip().lower()
    normalized = normalized.lstrip("#").strip()
    normalized = normalized.rstrip(".,!;: ").strip()
    return DECISION_PHRASES.get(normalized)


def sign_body(body: bytes, timestamp: int, nonce: str, secret: str) -> str:
    """HMAC-SHA256 over ``timestamp.nonce.body`` — the harness wire format."""
    if not secret:
        return ""
    payload = f"{timestamp}.".encode("utf-8") + nonce.encode("utf-8") + b"." + body
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


class ReplayGuard:
    """Reject a nonce/timestamp pair that was already accepted."""

    def __init__(self, ttl_seconds: int = CALLBACK_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()

    def check(self, nonce: str, timestamp: int) -> bool:
        now = int(time.time())
        with self._lock:
            self._prune(now)
            if nonce in self._seen:
                return False
            self._seen[nonce] = timestamp
            return True

    def _prune(self, now: int) -> None:
        expired = [
            nonce
            for nonce, timestamp in self._seen.items()
            if abs(now - timestamp) > self._ttl
        ]
        for nonce in expired:
            self._seen.pop(nonce, None)


class RateLimiter:
    """Fixed-window counter; enough to bound a runaway harness."""

    def __init__(self, per_minute: int = DEFAULT_RATE_PER_MINUTE) -> None:
        self._per_minute = max(1, int(per_minute))
        self._window_start = int(time.time())
        self._count = 0
        self._lock = threading.Lock()

    def allow(self) -> bool:
        now = int(time.time())
        with self._lock:
            if now - self._window_start >= 60:
                self._window_start = now
                self._count = 0
            if self._count >= self._per_minute:
                return False
            self._count += 1
            return True


@dataclass(slots=True)
class PendingPermission:
    permission_id: str
    run_id: str
    tool: str
    capability: str
    reason: str
    created_at: float = field(default_factory=time.time)
    agent_id: str = ""
    task_id: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    chat_id: int = 0
    event: threading.Event = field(default_factory=threading.Event, repr=False)
    decision: str = ""
    scope: str = "once"
    resolved: bool = False

    def wait(self, timeout: float) -> bool:
        return self.event.wait(timeout)

    def resolve(self, decision: str, scope: str) -> None:
        self.decision = decision
        self.scope = scope
        self.resolved = True
        self.event.set()

    def describe(self) -> dict[str, Any]:
        return {
            "permission_id": self.permission_id,
            "run_id": self.run_id,
            "tool": self.tool,
            "capability": self.capability,
            "reason": self.reason,
            "agent_id": self.agent_id,
            "task_id": self.task_id,
            "decision": self.decision,
            "scope": self.scope,
            "created_at": self.created_at,
            "chat_id": self.chat_id,
        }


class PermissionBroker:
    """Thread-safe registry of permissions waiting for an owner reply."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, PendingPermission] = {}

    def register(
        self,
        *,
        permission_id: str,
        run_id: str,
        tool: str,
        capability: str,
        reason: str,
        agent_id: str = "",
        task_id: str = "",
        args: dict[str, Any] | None = None,
        chat_id: int = 0,
    ) -> PendingPermission:
        pending = PendingPermission(
            permission_id=permission_id,
            run_id=run_id,
            tool=tool,
            capability=capability,
            reason=reason,
            agent_id=agent_id,
            task_id=task_id,
            args=args or {},
            chat_id=chat_id,
        )
        with self._lock:
            self._pending[permission_id] = pending
        LOGGER.info("permission %s pending (%s/%s)", permission_id, capability, tool)
        return pending

    def submit(self, permission_id: str, decision: str, scope: str = "once") -> bool:
        with self._lock:
            pending = self._pending.get(permission_id)
        if pending is None or pending.resolved:
            return False
        pending.resolve(decision, scope)
        with self._lock:
            self._pending.pop(permission_id, None)
        LOGGER.info("permission %s resolved %s/%s", permission_id, decision, scope)
        return True

    def resolve_oldest(self, decision: str, scope: str) -> str | None:
        pending = self.oldest_pending()
        if pending is None:
            return None
        if self.submit(pending.permission_id, decision, scope):
            return pending.permission_id
        return None

    def resolve_for_chat(self, chat_id: int, decision: str, scope: str) -> str | None:
        """Resolve the permission prompted in this chat, else the oldest one."""
        if not chat_id:
            return self.resolve_oldest(decision, scope)
        with self._lock:
            matches = [
                item
                for item in self._pending.values()
                if item.chat_id == int(chat_id)
            ]
        if matches:
            pending = min(matches, key=lambda item: item.created_at)
            if self.submit(pending.permission_id, decision, scope):
                return pending.permission_id
        return self.resolve_oldest(decision, scope)

    def oldest_pending(self) -> PendingPermission | None:
        with self._lock:
            if not self._pending:
                return None
            return min(self._pending.values(), key=lambda item: item.created_at)

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def list_pending(self) -> list[dict[str, Any]]:
        with self._lock:
            return [item.describe() for item in self._pending.values()]

    def forget(self, permission_id: str) -> None:
        with self._lock:
            self._pending.pop(permission_id, None)


_BROKER: PermissionBroker | None = None
_BROKER_LOCK = threading.Lock()


def configure_permission_broker(broker: PermissionBroker | None) -> None:
    global _BROKER
    with _BROKER_LOCK:
        _BROKER = broker


def get_permission_broker() -> PermissionBroker | None:
    with _BROKER_LOCK:
        return _BROKER


@dataclass(slots=True)
class PolicyDecision:
    decision: str  # allow | deny | ask
    scope: str = "once"
    source: str = ""


def args_fingerprint(capability: str, tool: str, args: dict[str, Any]) -> str:
    canonical = json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(f"{capability}|{tool}|{canonical}".encode("utf-8")).hexdigest()


class PermissionPolicy:
    """Exact memory > config > ask.

    The JSON store is the "memory" layer: an ``always`` decision taken in
    Telegram is remembered and reused. Config can auto-allow a capability or a
    concrete tool. Everything else asks the owner.
    """

    def __init__(
        self,
        config: Any | None = None,
        grants_path: Path | None = None,
    ) -> None:
        self._config = config
        self._grants_path = grants_path or GRANTS_PATH
        self._lock = threading.Lock()

    def decide(self, capability: str, tool: str, args: dict[str, Any]) -> PolicyDecision:
        capability = (capability or "").strip().lower()
        tool = (tool or "").strip()
        fingerprint = args_fingerprint(capability, tool, args)

        entry = self._match_memory(capability, tool, fingerprint)
        if entry is not None:
            return PolicyDecision(
                decision=entry.get("effect") or "deny",
                scope="always" if entry.get("effect") == "allow" else "once",
                source="memory",
            )

        config_policy = self._config_policy()
        if capability in set(config_policy.get("auto_allow_capabilities") or []):
            return PolicyDecision("allow", "session", "config")
        if tool in set(config_policy.get("auto_allow_tools") or []):
            return PolicyDecision("allow", "once", "config")
        default = str(config_policy.get("default") or "ask").strip().lower()
        if default == "allow":
            return PolicyDecision("allow", "session", "config")
        if default == "deny":
            return PolicyDecision("deny", "once", "config")
        return PolicyDecision("ask", "once", "default")

    def remember(
        self,
        decision: str,
        scope: str,
        capability: str,
        tool: str,
        args: dict[str, Any],
    ) -> None:
        if decision != "allow" or scope != "always":
            return
        entry = {
            "id": f"grant_{uuid.uuid4().hex}",
            "capability": capability,
            "tool": tool,
            "fingerprint": args_fingerprint(capability, tool, args),
            "effect": "allow",
            "scope": "always",
            "created_at": int(time.time()),
        }
        with self._lock:
            data = self._read_store()
            entries = data.setdefault("entries", [])
            entries[:] = [
                item
                for item in entries
                if not (
                    item.get("capability") == capability
                    and item.get("tool") == tool
                    and item.get("fingerprint") == entry["fingerprint"]
                )
            ]
            entries.append(entry)
            self._write_store(data)
        LOGGER.info("remembered always-allow for %s/%s", capability, tool)

    def list_grants(self) -> list[dict[str, Any]]:
        return list(self._read_store().get("entries") or [])

    def revoke(self, grant_id: str) -> bool:
        with self._lock:
            data = self._read_store()
            entries = data.get("entries") or []
            kept = [item for item in entries if item.get("id") != grant_id]
            if len(kept) == len(entries):
                return False
            data["entries"] = kept
            self._write_store(data)
            return True

    def _config_policy(self) -> dict[str, Any]:
        if self._config is None:
            return {}
        try:
            value = self._config.get_nested("harness", "policy", default={})
        except Exception:  # noqa: BLE001 - policy must never break a callback
            return {}
        return value if isinstance(value, dict) else {}

    def _match_memory(
        self, capability: str, tool: str, fingerprint: str
    ) -> dict[str, Any] | None:
        entries = self._read_store().get("entries") or []
        fallback = None
        for item in entries:
            if item.get("capability") != capability or item.get("tool") != tool:
                continue
            if item.get("fingerprint") == fingerprint:
                return item
            if not item.get("fingerprint"):
                fallback = item
        return fallback

    def _read_store(self) -> dict[str, Any]:
        try:
            data = json.loads(self._grants_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - missing/corrupt store means "ask"
            return {"version": 1, "entries": []}
        if not isinstance(data, dict):
            return {"version": 1, "entries": []}
        data.setdefault("entries", [])
        return data

    def _write_store(self, data: dict[str, Any]) -> None:
        try:
            self._grants_path.parent.mkdir(parents=True, exist_ok=True)
            self._grants_path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as exc:  # noqa: BLE001 - a failed remember is not fatal
            LOGGER.warning("could not persist permission grants: %s", exc)


def verify_callback(
    headers: Any,
    body: bytes,
    secret: str,
    previous: str = "",
    replay: ReplayGuard | None = None,
) -> tuple[bool, str]:
    """Verify the harness callback signature, timestamp window and nonce."""

    def header(name: str) -> str:
        try:
            value = headers.get(name)
        except Exception:  # noqa: BLE001
            return ""
        if value is None:
            return ""
        return str(value)

    provided = header("x-harness-signature")
    timestamp_raw = header("x-harness-timestamp")
    nonce = header("x-harness-nonce")
    if not provided or not timestamp_raw or not nonce:
        return False, "missing signature headers"
    try:
        timestamp = int(timestamp_raw)
    except (TypeError, ValueError):
        return False, "invalid timestamp"
    now = int(time.time())
    if abs(now - timestamp) > CALLBACK_TTL_SECONDS:
        return False, "timestamp outside the accepted window"

    candidates = [secret] + ([previous] if previous else [])
    matched = False
    for candidate in candidates:
        candidate_signature = sign_body(body, timestamp, nonce, candidate)
        if candidate_signature and hmac.compare_digest(candidate_signature, provided):
            matched = True
            break
    if not matched:
        return False, "bad signature"
    if replay is not None and not replay.check(nonce, timestamp):
        return False, "replayed callback"
    return True, ""


def prompt_text(pending: PendingPermission) -> str:
    lines = [f"🔐 Можна виконати {pending.tool}? ({pending.capability})"]
    if pending.reason:
        lines.append(str(pending.reason))
    lines.append("Напиши «дозволити» або «заборонити».")
    return "\n".join(lines)


__all__ = [
    "CALLBACK_TTL_SECONDS",
    "CAPABILITIES",
    "DECISION_PHRASES",
    "DECISIONS",
    "GRANTS_PATH",
    "PermissionBroker",
    "PermissionPolicy",
    "PolicyDecision",
    "PendingPermission",
    "RateLimiter",
    "ReplayGuard",
    "SCOPES",
    "args_fingerprint",
    "configure_permission_broker",
    "get_permission_broker",
    "parse_decision_text",
    "prompt_text",
    "sign_body",
    "verify_callback",
]
