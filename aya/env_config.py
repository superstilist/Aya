"""Environment loading and 9Router connection settings.

`.env` is the single source of truth for the native 9Router API:
``ENDPOINT`` (OpenAI-compatible base URL), ``API_KEY`` and ``MODEL_KEY``.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_ENV_PATH = _PROJECT_ROOT / ".env"
_LOADED = False
_ROUTER_KEY_CACHE: tuple[float, int, str] | None = None


def load_dotenv_file() -> None:
    """Load project-root .env into os.environ once; real env vars win."""
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    try:
        lines = _ENV_PATH.read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _pick(*names: str) -> str:
    for name in names:
        value = os.environ.get(name, "").strip().strip('"').strip("'")
        if value:
            return value
    return ""


def _router_key_from_db() -> str:
    """Read the active 9Router API key from the Compose router database.

    The router guards remote API access with its own key, which is separate
    from Aya's HTTP auth key in ``API_KEY``. Reading it avoids duplicating the
    secret in .env and never writes to the router database.
    """
    global _ROUTER_KEY_CACHE
    db_path = _PROJECT_ROOT / "data" / "9router" / "db" / "data.sqlite"
    if not db_path.is_file():
        return ""
    try:
        stat = db_path.stat()
        cache = _ROUTER_KEY_CACHE
        if cache is not None and cache[0] == stat.st_mtime and cache[1] == stat.st_size:
            return cache[2]
    except OSError:
        pass
    tmp_path: str | None = None
    try:
        # The router keeps its own file lock; copy the small db and read the
        # copy so we never touch the live database.
        with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as tmp:
            tmp_path = tmp.name
        shutil.copy2(db_path, tmp_path)
        connection = sqlite3.connect(tmp_path, timeout=2.0)
        try:
            row = connection.execute(
                "SELECT key FROM apiKeys WHERE isActive = 1 LIMIT 1"
            ).fetchone()
        finally:
            connection.close()
        key = str(row[0]).strip() if row and row[0] else ""
        try:
            stat = db_path.stat()
            _ROUTER_KEY_CACHE = (stat.st_mtime, stat.st_size, key)
        except OSError:
            pass
        return key
    except (sqlite3.Error, OSError, ValueError):
        return ""
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _flag(*names: str, default: bool = True) -> bool:
    raw = _pick(*names).lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


@dataclass(frozen=True, slots=True)
class HarnessSettings:
    url: str
    token: str
    timeout: float
    fallback_enabled: bool
    poll_interval: float = 1.0
    callback_secret: str = ""
    callback_secret_previous: str = ""
    permission_timeout: float = 300.0
    permissions_enabled: bool = False
    model_judge: bool = True

    @property
    def required(self) -> bool:
        return not self.fallback_enabled


@dataclass(frozen=True, slots=True)
class RouterSettings:
    endpoint: str
    api_key: str
    model: str

    @property
    def chat_url(self) -> str:
        base = self.endpoint.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        if base.endswith("/v1"):
            return base + "/chat/completions"
        return base + "/v1/chat/completions"


@dataclass(frozen=True, slots=True)
class VoiceSettings:
    endpoint: str
    api_key: str
    live_model: str
    live_fallback: str
    image_model: str
    tts_model: str
    transcribe_model: str

    @property
    def base_url(self) -> str:
        base = self.endpoint.rstrip("/")
        if base.endswith("/v1"):
            return base
        return base + "/v1"

    @property
    def speech_url(self) -> str:
        return self.base_url + "/audio/speech"

    @property
    def transcriptions_url(self) -> str:
        return self.base_url + "/audio/transcriptions"

    @property
    def images_url(self) -> str:
        return self.base_url + "/images/generations"

    @property
    def live_ws_url(self) -> str:
        base = self.base_url
        if base.endswith("/v1"):
            base = base[:-3]
        if base.startswith("https://"):
            ws_base = "wss://" + base[len("https://"):]
        elif base.startswith("http://"):
            ws_base = "ws://" + base[len("http://"):]
        else:
            ws_base = "ws://" + base
        return ws_base.rstrip("/") + "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"


def _write_env(text: str) -> None:
    """Write .env in place.

    A bind-mounted file (Docker) cannot be atomically replaced on Windows —
    os.replace() raises EBUSY — so write directly when replacement fails.
    """
    temp = _ENV_PATH.with_name(_ENV_PATH.name + ".tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, _ENV_PATH)
    except OSError:
        try:
            temp.unlink()
        except OSError:
            pass
        with open(_ENV_PATH, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)


def _clean_value(value: Any) -> str:
    return str(value or "").strip().replace("\r", " ").replace("\n", " ")


def update_env_values(values: dict[str, Any]) -> dict[str, str]:
    """Update known keys in `.env` in place, preserving comments and order.

    Values are also applied to ``os.environ`` so the running process sees them.
    Never pass a secret here unless you intend to store it in `.env`.
    """
    global _LOADED
    cleaned = {key: _clean_value(value) for key, value in values.items() if key}
    if not cleaned:
        return {}
    try:
        lines = _ENV_PATH.read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        lines = []
    result: list[str] = []
    updated: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in cleaned:
                result.append(f"{key}={cleaned[key]}")
                updated.add(key)
                continue
        result.append(line)
    for key, value in cleaned.items():
        if key not in updated:
            result.append(f"{key}={value}")
    _write_env("\n".join(result).rstrip() + "\n")
    for key, value in cleaned.items():
        os.environ[key] = value
    _LOADED = True
    return cleaned


def get_harness_settings() -> HarnessSettings:
    """Read aya-harness connection settings from environment / .env."""
    load_dotenv_file()
    try:
        timeout = float(_pick("AYA_HARNESS_TIMEOUT") or 30.0)
    except ValueError:
        timeout = 30.0
    try:
        poll_interval = float(_pick("AYA_HARNESS_POLL_INTERVAL") or 1.0)
    except ValueError:
        poll_interval = 1.0
    try:
        permission_timeout = float(_pick("AYA_HARNESS_PERMISSION_TIMEOUT") or 300.0)
    except ValueError:
        permission_timeout = 300.0
    return HarnessSettings(
        url=_pick("AYA_HARNESS_URL") or "http://127.0.0.1:8091",
        token=_pick("AYA_HARNESS_TOKEN"),
        timeout=max(1.0, min(timeout, 600.0)),
        fallback_enabled=_flag("AYA_HARNESS_FALLBACK_ENABLED", default=True),
        poll_interval=max(0.1, min(poll_interval, 30.0)),
        callback_secret=_pick("AYA_HARNESS_CALLBACK_SECRET"),
        callback_secret_previous=_pick("AYA_HARNESS_CALLBACK_SECRET_PREVIOUS"),
        permission_timeout=max(1.0, min(permission_timeout, 3600.0)),
        permissions_enabled=_flag("AYA_HARNESS_PERMISSIONS_ENABLED", default=False),
        model_judge=_flag("AYA_HARNESS_MODEL_JUDGE", default=True),
    )


def get_router_settings() -> RouterSettings:
    """Read 9Router settings from environment / .env."""
    load_dotenv_file()
    return RouterSettings(
        endpoint=_pick("ENDPOINT", "AYA_ENDPOINT", "OPENAI_BASE_URL", "BASE_URL"),
        api_key=_pick("NINEROUTER_API_KEY", "ROUTER_API_KEY")
        or _router_key_from_db()
        or _pick("API_KEY", "AYA_API_KEY", "OPENAI_API_KEY"),
        model=_pick("MODEL_KEY", "MODEL", "MODEL_ID", "AYA_MODEL", "OPENAI_MODEL")
        or "default",
    )


def get_voice_settings(config: dict[str, Any] | None = None) -> VoiceSettings:
    """Read voice, TTS, transcribe, image-gen, and live-call settings."""
    load_dotenv_file()
    cfg = config or {}
    if not cfg:
        try:
            from aya.core.config.manager import ConfigManager

            cfg = ConfigManager().get_nested("voice", default={}) or {}
        except Exception:  # noqa: BLE001
            cfg = {}
    return VoiceSettings(
        endpoint=_pick("VOICE_ENDPOINT", "AYA_VOICE_ENDPOINT")
        or str(cfg.get("endpoint") or "http://127.0.0.1:2048/v1").strip(),
        api_key=_pick("VOICE_API_KEY", "AYA_VOICE_API_KEY", "API_KEY"),
        live_model=_pick("VOICE_LIVE_MODEL", "AYA_VOICE_LIVE_MODEL")
        or str(cfg.get("live_model") or "gemini-4-live").strip(),
        live_fallback=_pick("VOICE_LIVE_FALLBACK", "AYA_VOICE_LIVE_FALLBACK")
        or str(cfg.get("live_fallback") or "gemini-3.8-live").strip(),
        image_model=_pick("VOICE_IMAGE_MODEL", "AYA_VOICE_IMAGE_MODEL")
        or str(cfg.get("image_model") or "gemini-3.1-flash-lite-image").strip(),
        tts_model=_pick("VOICE_TTS_MODEL", "AYA_VOICE_TTS_MODEL")
        or str(cfg.get("tts_model") or "gemini-3.8-flash-tts").strip(),
        transcribe_model=_pick("VOICE_TRANSCRIBE_MODEL", "AYA_VOICE_TRANSCRIBE_MODEL")
        or str(cfg.get("transcribe_model") or "gemini-3.5-transcribe").strip(),
    )


__all__ = [
    "HarnessSettings",
    "RouterSettings",
    "VoiceSettings",
    "get_harness_settings",
    "get_router_settings",
    "get_voice_settings",
    "load_dotenv_file",
]
