"""Owner-controlled Telegram runtime settings.

``config.toml`` provides the initial values. Commands such as ``/mute`` and
``/proactive off`` update this small persistent store, which both the
Telegram thread and the API process read, so changes take effect without a
restart.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONTROL_PATH = _PROJECT_ROOT / "data" / "telegram_control.json"

HELP_TEXT = """Aya Telegram controls
/help - this message
/status - current settings
/whoami - your Telegram ids
/mute [minutes] - stop replying (default 60)
/unmute - resume replies
/sleep [minutes] - sleep mode (consolidate diary; wake with "up Aya")
/wake - wake Aya from sleep
/auto on|off - auto-reply to incoming messages
/proactive on|off - proactive messages
/groups on|off - answer in groups
/allow <id|@username> - only listed people can talk
/allow all - open DMs to everyone
/deny <id|@username> - remove from allowlist
/allowlist - show allowed people and mode
/call <@user|id|owner> - call somebody with Aya's voice
/hangup [user_id] - end the current call
/calls - list active calls
/diary <query> - search the diary
/forget <entry_id> - delete a diary entry"""


@dataclass
class TelegramControlState:
    owner_id: int = 0
    allowed_users: list[str] = field(default_factory=list)
    allow_all: bool = True
    allow_groups: bool = False
    proactive_enabled: bool = True
    auto_reply: bool = True
    muted_until: float = 0.0
    sleeping: bool = False
    sleep_started_at: float = 0.0
    sleep_until: float = 0.0
    sleep_reason: str = ""
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        now = time.time()
        data = asdict(self)
        data["muted"] = self.muted_until > now
        data["sleeping_active"] = bool(
            self.sleeping and (not self.sleep_until or self.sleep_until > now)
        )
        return data


def normalize_user_ref(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.lstrip("-").isdigit():
        return str(int(text))
    return "@" + text.lstrip("@").lower()


def _matches(ref: str, user_id: int, username: str) -> bool:
    if not ref:
        return False
    if ref.lstrip("-").isdigit():
        return int(ref) == int(user_id or 0)
    return ref.lstrip("@").lower() == (username or "").lstrip("@").lower()


class TelegramControlStore:
    """Thread-safe, atomically persisted Telegram control settings."""

    def __init__(self, path: str | Path = DEFAULT_CONTROL_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._state = self._read()
        if not self.path.exists():
            self._write()

    def _read(self) -> TelegramControlState:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return TelegramControlState()
        if not isinstance(raw, dict):
            return TelegramControlState()
        allowed = raw.get("allowed_users")
        allowed_users = [
            ref
            for value in (allowed if isinstance(allowed, list) else [])
            if (ref := normalize_user_ref(value))
        ]
        return TelegramControlState(
            owner_id=int(raw.get("owner_id", 0) or 0),
            allowed_users=allowed_users,
            allow_all=bool(raw.get("allow_all", not allowed_users)),
            allow_groups=bool(raw.get("allow_groups", False)),
            proactive_enabled=bool(raw.get("proactive_enabled", True)),
            auto_reply=bool(raw.get("auto_reply", True)),
            muted_until=float(raw.get("muted_until", 0) or 0),
            sleeping=bool(raw.get("sleeping", False)),
            sleep_started_at=float(raw.get("sleep_started_at", 0) or 0),
            sleep_until=float(raw.get("sleep_until", 0) or 0),
            sleep_reason=str(raw.get("sleep_reason", "") or ""),
            updated_at=float(raw.get("updated_at", 0) or 0),
        )

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=self.path.parent, prefix="tmp_telegram_control_", suffix=".json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(
                    asdict(self._state), stream, ensure_ascii=False, indent=2
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_path, self.path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def configure_defaults(
        self,
        *,
        allowed_users: list[Any] | None = None,
        allow_all: bool | None = None,
        allow_groups: bool | None = None,
        proactive_enabled: bool | None = None,
        owner_id: int | None = None,
    ) -> None:
        """Apply config defaults without overriding explicit runtime changes."""
        with self._lock:
            if self.path.exists() and self._state.updated_at:
                return
            changed = False
            if allowed_users is not None:
                self._state.allowed_users = self._dedupe(allowed_users)
                changed = True
            if allow_all is None and allowed_users is not None:
                allow_all = not self._state.allowed_users
            if allow_all is not None:
                self._state.allow_all = bool(allow_all)
                changed = True
            if allow_groups is not None:
                self._state.allow_groups = bool(allow_groups)
                changed = True
            if proactive_enabled is not None:
                self._state.proactive_enabled = bool(proactive_enabled)
                changed = True
            if owner_id:
                self._state.owner_id = int(owner_id)
                changed = True
            if changed:
                self._state.updated_at = time.time()
                self._write()

    def ensure_owner(self, owner_id: int) -> None:
        """Set the owner only when none is configured.

        The logged-in bot account is not the human owner; configuration
        (``[telegram] owner_id``) wins and is never overwritten at startup.
        """
        if not owner_id:
            return
        with self._lock:
            if not self._state.owner_id:
                self._state.owner_id = int(owner_id)
                self._touch()

    @staticmethod
    def _dedupe(values: list[Any]) -> list[str]:
        result: list[str] = []
        for value in values:
            ref = normalize_user_ref(value)
            if ref and ref not in result:
                result.append(ref)
        return result

    def _touch(self) -> None:
        self._state.updated_at = time.time()
        self._write()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._state = self._read()
            return self._state.to_dict()

    def is_owner(self, user_id: int) -> bool:
        with self._lock:
            self._state = self._read()
            return bool(self._state.owner_id) and int(user_id or 0) == int(
                self._state.owner_id
            )

    def is_allowed(self, user_id: int, username: str = "") -> bool:
        with self._lock:
            self._state = self._read()
            if self._state.allow_all:
                return True
            return any(
                _matches(ref, user_id, username)
                for ref in self._state.allowed_users
            )

    def is_muted(self, *, now: float | None = None) -> bool:
        with self._lock:
            self._state = self._read()
            return self._state.muted_until > (time.time() if now is None else now)

    def proactive_enabled(self, default: bool = True) -> bool:
        with self._lock:
            self._state = self._read()
            return self._state.proactive_enabled if self._state.updated_at else default

    def allow_groups(self, default: bool = False) -> bool:
        with self._lock:
            self._state = self._read()
            return self._state.allow_groups if self._state.updated_at else default

    def allow_all(self) -> bool:
        with self._lock:
            self._state = self._read()
            return self._state.allow_all

    def auto_reply_enabled(self) -> bool:
        with self._lock:
            self._state = self._read()
            return self._state.auto_reply

    def mute(self, minutes: float = 60.0) -> float:
        with self._lock:
            minutes = max(1.0, float(minutes))
            self._state.muted_until = time.time() + minutes * 60
            self._touch()
            return self._state.muted_until

    def unmute(self) -> None:
        with self._lock:
            self._state.muted_until = 0.0
            self._touch()

    def is_sleeping(self, *, now: float | None = None) -> bool:
        with self._lock:
            self._state = self._read()
            if not self._state.sleeping:
                return False
            current = time.time() if now is None else now
            if self._state.sleep_until and current >= self._state.sleep_until:
                self._state.sleeping = False
                self._state.sleep_started_at = 0.0
                self._state.sleep_until = 0.0
                self._state.sleep_reason = ""
                self._touch()
                return False
            return True

    def enter_sleep(
        self, minutes: float | None = 480.0, *, reason: str = ""
    ) -> float:
        with self._lock:
            now = time.time()
            until = 0.0
            if minutes is not None and float(minutes) > 0:
                until = now + max(1.0, float(minutes)) * 60.0
            self._state.sleeping = True
            self._state.sleep_started_at = now
            self._state.sleep_until = until
            self._state.sleep_reason = str(reason or "").strip()[:200]
            self._touch()
            return until

    def wake(self) -> dict[str, Any]:
        with self._lock:
            self._state = self._read()
            info = {
                "was_sleeping": bool(self._state.sleeping),
                "started_at": float(self._state.sleep_started_at or 0.0),
                "reason": str(self._state.sleep_reason or ""),
            }
            if self._state.sleeping or self._state.sleep_until:
                self._state.sleeping = False
                self._state.sleep_started_at = 0.0
                self._state.sleep_until = 0.0
                self._state.sleep_reason = ""
                self._touch()
            return info

    def set_auto_reply(self, enabled: bool) -> None:
        with self._lock:
            self._state.auto_reply = bool(enabled)
            self._touch()

    def set_proactive(self, enabled: bool) -> None:
        with self._lock:
            self._state.proactive_enabled = bool(enabled)
            self._touch()

    def set_allow_groups(self, enabled: bool) -> None:
        with self._lock:
            self._state.allow_groups = bool(enabled)
            self._touch()

    def set_allow_all(self, enabled: bool) -> None:
        with self._lock:
            self._state.allow_all = bool(enabled)
            self._touch()

    def add_allowed(self, value: Any) -> str:
        ref = normalize_user_ref(value)
        if not ref:
            raise ValueError("id or username is required")
        with self._lock:
            self._state.allowed_users = self._dedupe(
                [*self._state.allowed_users, ref]
            )
            self._touch()
        return ref

    def remove_allowed(self, value: Any) -> bool:
        ref = normalize_user_ref(value)
        with self._lock:
            before = len(self._state.allowed_users)
            self._state.allowed_users = [
                item for item in self._state.allowed_users if item != ref
            ]
            if len(self._state.allowed_users) == before:
                return False
            if not self._state.allowed_users:
                # Removing the last entry closes the allowlist instead of
                # silently switching back to "everyone is allowed".
                self._state.allow_all = False
            self._touch()
            return True

    def update(self, **values: Any) -> dict[str, Any]:
        with self._lock:
            if "proactive_enabled" in values:
                self._state.proactive_enabled = bool(values["proactive_enabled"])
            if "allow_groups" in values:
                self._state.allow_groups = bool(values["allow_groups"])
            if "allow_all" in values:
                self._state.allow_all = bool(values["allow_all"])
            if "auto_reply" in values:
                self._state.auto_reply = bool(values["auto_reply"])
            if "allowed_users" in values and isinstance(
                values["allowed_users"], list
            ):
                self._state.allowed_users = self._dedupe(values["allowed_users"])
            if "muted_until" in values:
                self._state.muted_until = float(values["muted_until"] or 0)
            if values.get("unmute"):
                self._state.muted_until = 0.0
            self._touch()
            return self._state.to_dict()


def parse_command(text: str) -> tuple[str, str] | None:
    """Parse ``/command args`` (optionally ``/command@name args``)."""
    value = str(text or "").strip()
    if not value.startswith("/") or len(value) < 2:
        return None
    head, _, rest = value.partition(" ")
    name = head[1:].split("@", 1)[0].strip().lower()
    if not name or not name.replace("_", "").isalnum():
        return None
    return name, rest.strip()


_DEFAULT_STORE: TelegramControlStore | None = None
_DEFAULT_LOCK = threading.RLock()


def get_default_control_store(config: Any = None) -> TelegramControlStore:
    """Return the process-wide control store, applying config defaults once."""
    global _DEFAULT_STORE
    with _DEFAULT_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = TelegramControlStore()
            telegram_cfg = (
                config.get_nested("telegram", default={}) if config else {}
            ) or {}
            configured_users = list(telegram_cfg.get("allowed_users") or [])
            _DEFAULT_STORE.configure_defaults(
                allowed_users=configured_users,
                allow_all=not configured_users,
                allow_groups=bool(telegram_cfg.get("allow_groups", False)),
                proactive_enabled=bool(
                    telegram_cfg.get("proactive_enabled", True)
                ),
                owner_id=telegram_cfg.get("owner_id"),
            )
        return _DEFAULT_STORE


__all__ = [
    "DEFAULT_CONTROL_PATH",
    "HELP_TEXT",
    "TelegramControlState",
    "TelegramControlStore",
    "get_default_control_store",
    "normalize_user_ref",
    "parse_command",
]
