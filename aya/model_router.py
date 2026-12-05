"""Role-based model routing over the single 9Router endpoint.

Two control modes:
- ``fast``: small model for short/simple turns, big model for hard turns.
- ``agent``: big model orchestrates, small/code model executes sub-tasks.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from aya.env_config import RouterSettings, get_router_settings

LOGGER = logging.getLogger("aya.model_router")

DEFAULT_ROLES: dict[str, str] = {
    "big": "codex",
    "small": "gemini/gemini-3.5-flash-lite",
    "code": "mistral/codestral-latest",
    "vision": "gemini/gemini-3.5-flash-lite",
    "fallback": "codex",
}

_CODE = re.compile(
    r"\b(code|coding|function|bug|traceback|test|pytest|refactor|repo|repository|"
    r"python|rust|typescript|javascript|docker|git|commit|diff|implement|debug|"
    r"compile|syntax|api)\b",
    re.IGNORECASE,
)
_VISION = re.compile(
    r"\b(image|photo|picture|screenshot|sticker|gif|voice|audio|video|watch|look)\b",
    re.IGNORECASE,
)
_SIMPLE = re.compile(
    r"^(?:hi|hello|hey|ok|okay|yes|no|thanks|thank you|привіт|ок|дякую|"
    r"what time|weather|temp)\b",
    re.IGNORECASE,
)
_HARD = re.compile(
    r"\b(explain|proof|prove|compare|analysis|analyze|design|architect|plan|"
    r"strategy|theory|quantum|halting|algorithm|complexity|trade-?offs?|"
    r"why|how (?:does|do|can|should)|step[- ]by[- ]step|research|evaluate|"
    r"optimize|refactor|implement|debug)\b",
    re.IGNORECASE,
)


class ModelRouter:
    """Pick a 9Router model id from config roles and request context."""

    def __init__(
        self,
        settings: RouterSettings | None = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.settings = settings or get_router_settings()
        cfg = config or {}
        roles = dict(DEFAULT_ROLES)
        for role in roles:
            value = str(cfg.get(role) or "").strip()
            if value:
                roles[role] = value
        self.roles = roles
        self.enabled = str(cfg.get("enabled", "true")).lower() != "false"
        self.agent_control = str(cfg.get("agent_control", "true")).lower() != "false"

    def role_model(self, role: str) -> str:
        return self.roles.get(role) or self.settings.model or DEFAULT_ROLES["big"]

    def select(
        self,
        query: str = "",
        *,
        source: str = "",
        task: str = "",
        explicit: str | None = None,
    ) -> str:
        if explicit and explicit.strip():
            return explicit.strip()
        if not self.enabled:
            return self.settings.model or self.role_model("big")
        text = str(query or "").strip()
        lowered = task.strip().lower()
        if lowered in {"code", "coding", "repo", "debug"} or _CODE.search(text):
            return self.role_model("code")
        if lowered in {"vision", "image", "audio", "video"} or _VISION.search(text):
            return self.role_model("vision")
        if _HARD.search(text):
            return self.role_model("big")
        if source == "telegram" and _is_short_turn(text):
            return self.role_model("small")
        if _is_short_turn(text) and not _CODE.search(text):
            return self.role_model("small")
        return self.role_model("big")

    def control_model(self) -> str:
        return self.role_model("big") if self.agent_control else self.role_model("small")

    def worker_model(self, task: str = "") -> str:
        if task.strip().lower() in {"code", "coding", "repo", "debug"}:
            return self.role_model("code")
        return self.role_model("small")

    async def chat(
        self,
        client: Any,
        messages: list[dict[str, Any]],
        *,
        query: str = "",
        source: str = "",
        task: str = "",
        explicit: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        effective_task = task
        if not effective_task and _messages_have_images(messages):
            effective_task = "vision"
        model = self.select(query, source=source, task=effective_task, explicit=explicit)
        result = await client.chat(messages=messages, model=model, **kwargs)
        if not self._needs_fallback(result) or model == self.role_model("fallback"):
            return result
        fallback = self.role_model("fallback")
        LOGGER.warning("Model %s failed; falling back to %s", model, fallback)
        return await client.chat(messages=messages, model=fallback, **kwargs)

    def catalog(self) -> list[dict[str, str]]:
        models: list[dict[str, str]] = []
        seen: set[str] = set()
        for role in ("big", "small", "code", "vision", "fallback"):
            model = self.role_model(role)
            if model in seen:
                continue
            seen.add(model)
            models.append({"id": model, "object": "model", "owned_by": f"aya:{role}"})
        return models

    @staticmethod
    def _needs_fallback(result: dict[str, Any]) -> bool:
        if not result or result.get("error"):
            return True
        status = int(result.get("status") or 200)
        return status == 429 or status >= 500


def _messages_have_images(messages: list[dict[str, Any]]) -> bool:
    """Return True when any message carries an ``image_url`` multimodal part."""
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                return True
    return False


def _is_short_turn(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return True
    if _SIMPLE.match(stripped):
        return True
    return len(stripped) <= 32 and "\n" not in stripped


_DEFAULT_ROUTER: ModelRouter | None = None


def get_model_router(config: dict[str, Any] | None = None) -> ModelRouter:
    global _DEFAULT_ROUTER
    if _DEFAULT_ROUTER is None:
        _DEFAULT_ROUTER = ModelRouter(config=config)
    return _DEFAULT_ROUTER


def configure_model_router(router: ModelRouter | None) -> None:
    global _DEFAULT_ROUTER
    _DEFAULT_ROUTER = router


__all__ = [
    "DEFAULT_ROLES",
    "ModelRouter",
    "configure_model_router",
    "get_model_router",
]
