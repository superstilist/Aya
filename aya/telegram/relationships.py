"""Persistent relationship profiles between Aya and every Telegram user.

The profile is deliberately plain JSON: one record per chat with closeness,
trust, boundaries, memories, important events and an emotional history. It feeds
the system prompt so Aya treats people as individuals, and it is updated from
real interactions (not reset per message).

Memory extraction writes through to ``aya/memory/entities.py`` so there is no
second, parallel knowledge base.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RELATIONS_PATH = _PROJECT_ROOT / "data" / "telegram_relations.json"
_LOCK = threading.RLock()

_MAX_MEMORIES = 40
_MAX_EVENTS = 60
_MAX_EMOTIONS = 80
_POSITIVE_STEP = 0.04
_NEGATIVE_STEP = 0.06
_MAX_BOUNDARIES = 20
_MAX_PREFERENCES = 30

# Deterministic signals only: no randomness, so the same conversation produces
# the same profile drift on any run.
_POSITIVE = (
    "❤️", "😍", "😊", "🙂", "😂", "🤣", "👍", "🔥", "💜", "💙", "😻", "🥰",
    "🎉", "👏", "😁", "🤗", "🙌", "💛", "💚", "💖", "✨", "💋",
    "thanks", "thank you", "дякую", "дякую!", "круто", "класно", "люблю",
    "love", "super", " awesome", "ня", "мило", "бажаю", "обіймаю",
)
_NEGATIVE = (
    "💀", "👎", "😡", "🤬", "😢", "😭", "😠", "😤", "🙄", "💔", "sucks", "stupid", "idiot", "dumb",
    "бісиш", "ідіот", "тупо", "жахливо", "гидота", "fiction", "лжи", "брехня",
)

_WORDS = re.compile(r"[^\W_]+", re.UNICODE)


def _key(value: str) -> str:
    return " ".join(_WORDS.findall(str(value or "").casefold()))[:80]


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


class RelationshipStore:
    """One JSON document: ``{"version": 1, "profiles": {chat_id: {...}}}``."""

    def __init__(self, path: str | Path = DEFAULT_RELATIONS_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    # ------------------------------------------------------------- persistence
    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 1, "profiles": {}}
        except (json.JSONDecodeError, OSError):
            return {"version": 1, "profiles": {}}
        if not isinstance(raw, dict) or not isinstance(raw.get("profiles"), dict):
            return {"version": 1, "profiles": {}}
        return raw

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(
            dir=self.path.parent, prefix="tmp_telegram_relations_", suffix=".json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.path)
        finally:
            try:
                os.unlink(temp_path)
            except OSError:
                pass

    # ------------------------------------------------------------------ access
    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            data = self._read()
            return [dict(row) for row in data["profiles"].values() if isinstance(row, dict)]

    def get(self, chat_id: int | str) -> dict[str, Any] | None:
        with self._lock:
            data = self._read()
            row = data["profiles"].get(str(int(chat_id)))
            return dict(row) if isinstance(row, dict) else None

    def ensure(
        self,
        chat_id: int | str,
        *,
        name: str = "",
        username: str = "",
        user_id: int = 0,
        is_owner: bool = False,
    ) -> dict[str, Any]:
        key = str(int(chat_id))
        with self._lock:
            data = self._read()
            profile = data["profiles"].get(key)
            if not isinstance(profile, dict):
                now = time.time()
                profile = {
                    "chat_id": int(chat_id),
                    "name": str(name or ""),
                    "username": str(username or "").lstrip("@").lower(),
                    "user_id": int(user_id or 0),
                    "is_owner": bool(is_owner),
                    "relationship_type": "owner" if is_owner else "acquaintance",
                    "closeness": 0.9 if is_owner else 0.2,
                    "trust": 0.9 if is_owner else 0.3,
                    "familiarity": 0.9 if is_owner else 0.0,
                    "positive_count": 0,
                    "negative_count": 0,
                    "communication_style": "",
                    "preferences": [],
                    "boundaries": [],
                    "memories": [],
                    "important_events": [],
                    "emotional_history": [],
                    "notes": "",
                    "last_seen_at": now,
                    "created_at": now,
                }
                data["profiles"][key] = profile
                self._write(data)
                return dict(profile)
            changed = False
            for field, value in (
                ("name", name),
                ("username", username),
                ("user_id", user_id),
            ):
                if value and str(profile.get(field) or "") != str(value).lstrip("@"):
                    profile[field] = int(value) if field == "user_id" else str(value).lstrip("@").lower()
                    changed = True
            if is_owner and not profile.get("is_owner"):
                profile["is_owner"] = True
                profile["relationship_type"] = "owner"
                profile["closeness"] = max(float(profile.get("closeness") or 0), 0.9)
                profile["trust"] = max(float(profile.get("trust") or 0), 0.9)
                changed = True
            if changed:
                self._write(data)
            return dict(profile)

    # ------------------------------------------------------------------ update
    @staticmethod
    def _merge_list(current: Any, incoming: Any, cap: int) -> list[Any]:
        rows = [row for row in current or [] if isinstance(row, (str, int, float))]
        seen = {_key(str(row)) for row in rows}
        for row in incoming or []:
            if not isinstance(row, (str, int, float)):
                continue
            key = _key(str(row))
            if key and key not in seen:
                rows.append(row)
                seen.add(key)
        return rows[-cap:]

    def update(
        self,
        chat_id: int | str,
        patch: dict[str, Any],
        *,
        actor: str = "",
    ) -> dict[str, Any]:
        """Apply a model-written profile patch; numbers drift, lists merge."""
        key = str(int(chat_id))
        with self._lock:
            data = self._read()
            profile = data["profiles"].get(key)
            if not isinstance(profile, dict):
                profile = self.ensure(chat_id)
                data = self._read()
                profile = data["profiles"].setdefault(key, profile)
            for field in ("closeness", "trust", "familiarity"):
                if field in patch and isinstance(patch[field], (int, float)):
                    current = _clamp(float(profile.get(field) or 0))
                    target = _clamp(float(patch[field]))
                    # Move a fraction toward the requested value: relationships
                    # develop, they do not teleport.
                    profile[field] = round(current + (target - current) * 0.35, 4)
            for field in (
                "relationship_type", "communication_style", "notes", "name", "username"
            ):
                if patch.get(field) not in (None, ""):
                    profile[field] = str(patch[field])
            if "preferences" in patch:
                profile["preferences"] = self._merge_list(
                    profile.get("preferences"), patch["preferences"], _MAX_PREFERENCES
                )
            if "boundaries" in patch:
                profile["boundaries"] = self._merge_list(
                    profile.get("boundaries"), patch["boundaries"], _MAX_BOUNDARIES
                )
            if patch.get("memory"):
                self._add_memory(profile, str(patch["memory"]), at=time.time())
            profile["updated_at"] = time.time()
            if actor:
                profile["last_actor"] = actor
            self._write(data)
            return dict(profile)

    # ------------------------------------------------------------------- events
    @staticmethod
    def _add_memory(profile: dict[str, Any], text: str, *, at: float) -> None:
        text = str(text or "").strip()
        if not text:
            return
        rows = list(profile.get("memories") or [])
        key = _key(text)
        if key and any(_key(str(row)) == key for row in rows):
            return
        rows.append(text[:400])
        profile["memories"] = rows[-_MAX_MEMORIES:]
        profile["last_memory_at"] = at

    def record_event(self, chat_id: int | str, text: str, *, valence: float = 0.0) -> dict[str, Any]:
        key = str(int(chat_id))
        now = time.time()
        with self._lock:
            data = self._read()
            profile = data["profiles"].get(key)
            if not isinstance(profile, dict):
                profile = self.ensure(chat_id)
                data = self._read()
                profile = data["profiles"].setdefault(key, profile)
            events = list(profile.get("important_events") or [])
            entry = {"at": now, "text": str(text or "")[:300]}
            if valence:
                entry["valence"] = round(float(valence), 3)
            events.append(entry)
            profile["important_events"] = events[-_MAX_EVENTS:]
            self._bump_locked(profile, valence, reason="event")
            self._write(data)
            return dict(profile)

    def _bump_locked(self, profile: dict[str, Any], valence: float, *, reason: str) -> None:
        valence = _clamp(float(valence or 0), -1.0, 1.0)
        step = _POSITIVE_STEP if valence >= 0 else _NEGATIVE_STEP
        closeness = _clamp(float(profile.get("closeness") or 0) + abs(valence) * step)
        trust = _clamp(
            float(profile.get("trust") or 0) + abs(valence) * step * (1.0 if valence > 0 else -1.0)
        )
        profile["closeness"] = round(closeness, 4)
        profile["trust"] = round(trust, 4)
        profile["positive_count"] = int(profile.get("positive_count") or 0) + (1 if valence > 0.15 else 0)
        profile["negative_count"] = int(profile.get("negative_count") or 0) + (1 if valence < -0.15 else 0)
        history = list(profile.get("emotional_history") or [])
        history.append({"at": time.time(), "valence": round(valence, 3), "reason": reason})
        profile["emotional_history"] = history[-_MAX_EMOTIONS:]
        self.apply_emotion_locked(valence)

    def apply_emotion_locked(self, valence: float) -> dict[str, float]:
        """Move Aya's persistent emotional state a little; returns the deltas."""
        try:
            from aya.core.state import StateManager

            manager = StateManager.get_instance()
            state = manager.get()
            emotions = dict(state.emotional_state or {})
            happiness = _clamp(float(emotions.get("happiness", 0.6)) + valence * 0.05)
            calm = _clamp(float(emotions.get("calm", 0.6)) + (0.02 if valence >= 0 else -0.03))
            curiosity = _clamp(float(emotions.get("curiosity", 0.6)) + 0.005)
            emotions.update({"happiness": round(happiness, 4), "calm": round(calm, 4), "curiosity": round(curiosity, 4)})
            state.update(emotional_state=emotions)
            return {
                "happiness": round(happiness, 4),
                "calm": round(calm, 4),
                "curiosity": round(curiosity, 4),
            }
        except Exception:  # noqa: BLE001 - emotion is best-effort, never fatal
            return {}

    # -------------------------------------------------------------- interaction
    def observe(
        self,
        chat_id: int | str,
        text: str,
        *,
        outbound: bool = False,
        reactions: str = "",
    ) -> dict[str, Any]:
        """Fold one real interaction into the profile + Aya's mood."""
        body = f"{text or ''} {reactions or ''}".casefold()
        hits_positive = sum(1 for token in _POSITIVE if token.casefold() in body)
        hits_negative = sum(1 for token in _NEGATIVE if token.casefold() in body)
        valence = (hits_positive - hits_negative) * 0.2
        if not outbound and not valence:
            # Plain contact still builds familiarity, never drifts the mood.
            valence = 0.0
        profile = self.get(chat_id) or self.ensure(chat_id)
        key = str(int(chat_id))
        now = time.time()
        with self._lock:
            data = self._read()
            profile = data["profiles"].get(key)
            if not isinstance(profile, dict):
                profile = self.ensure(chat_id)
                data = self._read()
                profile = data["profiles"].setdefault(key, profile)
            profile["familiarity"] = round(
                _clamp(float(profile.get("familiarity") or 0) + 0.01), 4
            )
            profile["message_count"] = int(profile.get("message_count") or 0) + 1
            profile["last_seen_at"] = now
            if valence:
                self._bump_locked(profile, valence, reason="interaction")
            self._write(data)
            return dict(profile)

    def remember(self, chat_id: int | str, text: str) -> dict[str, Any]:
        """Store a meaningful line both in the profile and the entity graph."""
        key = str(int(chat_id))
        now = time.time()
        with self._lock:
            data = self._read()
            profile = data["profiles"].get(key)
            if not isinstance(profile, dict):
                profile = self.ensure(chat_id)
                data = self._read()
                profile = data["profiles"].setdefault(key, profile)
            self._add_memory(profile, text, at=now)
            self._write(data)
        try:
            from aya.memory.entities import get_default_memory_graph

            graph = get_default_memory_graph()
            name = str(profile.get("name") or profile.get("username") or key)
            graph.note(name, "person", "relation_note", str(text)[:400], source_entry_id=f"tg:{key}")
            graph.ingest_text(str(text), source_entry_id=f"tg:{key}", source="telegram")
        except Exception:  # noqa: BLE001
            pass
        return dict(profile)

    # --------------------------------------------------------------- rendering
    @staticmethod
    def has_signal(profile: dict[str, Any]) -> bool:
        """True once a person is more than a blank default profile."""
        if int(profile.get("message_count") or 0) > 0:
            return True
        return any(
            profile.get(key)
            for key in (
                "memories", "important_events", "preferences", "boundaries",
                "communication_style", "notes", "emotional_history",
            )
        )

    @staticmethod
    def render_brief(profile: dict[str, Any], *, max_chars: int = 420) -> str:
        """One-line-per-fact profile, hard-capped so prompts stay in budget."""
        name = str(profile.get("name") or profile.get("username") or "someone")
        username = str(profile.get("username") or "")
        parts = [
            f"<relationship name=\"{name}\" username=\"{username}\">",
            f"type={profile.get('relationship_type') or 'unknown'} "
            f"closeness={profile.get('closeness')} trust={profile.get('trust')} "
            f"familiarity={profile.get('familiarity')}",
        ]
        if profile.get("communication_style"):
            parts.append(f"style: {profile['communication_style']}")
        if profile.get("boundaries"):
            parts.append("no: " + "; ".join(str(row) for row in profile["boundaries"][:2]))
        if profile.get("preferences"):
            parts.append("likes: " + "; ".join(str(row) for row in profile["preferences"][:3]))
        if profile.get("memories"):
            parts.append("remember: " + " | ".join(str(row) for row in profile["memories"][-2:]))
        events = [row for row in (profile.get("important_events") or []) if isinstance(row, dict)]
        if events:
            parts.append("events: " + " | ".join(str(row.get("text")) for row in events[-2:]))
        if profile.get("notes"):
            parts.append(f"notes: {profile['notes']}")
        parts.append("</relationship>")
        text = "\n".join(parts)
        if len(text) > max_chars:
            text = text[: max_chars - 1] + "…"
        return text

    @staticmethod
    def render(profile: dict[str, Any], *, limit_memories: int = 4) -> str:
        name = str(profile.get("name") or profile.get("username") or "someone")
        username = str(profile.get("username") or "")
        lines = [
            f"<relationship name=\"{name}\" username=\"{username}\">",
            f"type={profile.get('relationship_type') or 'unknown'} "
            f"closeness={profile.get('closeness')} trust={profile.get('trust')} "
            f"familiarity={profile.get('familiarity')}",
        ]
        if profile.get("communication_style"):
            lines.append(f"style: {profile['communication_style']}")
        if profile.get("boundaries"):
            lines.append("boundaries: " + "; ".join(str(row) for row in profile["boundaries"][:6]))
        if profile.get("preferences"):
            lines.append("likes: " + "; ".join(str(row) for row in profile["preferences"][:8]))
        if profile.get("memories"):
            lines.append("shared memories:")
            for row in profile["memories"][-limit_memories:]:
                lines.append(f"- {row}")
        events = [row for row in (profile.get("important_events") or []) if isinstance(row, dict)]
        if events:
            lines.append("recent events:")
            for row in events[-3:]:
                lines.append(f"- {row.get('text')}")
        if profile.get("notes"):
            lines.append(f"notes: {profile['notes']}")
        lines.append("</relationship>")
        return "\n".join(lines)

    def render_for(self, chat_id: int | str) -> str:
        profile = self.get(chat_id)
        return self.render(profile) if profile else ""


_DEFAULT_STORE: RelationshipStore | None = None
_DEFAULT_LOCK = threading.RLock()


def get_default_relationship_store() -> RelationshipStore:
    global _DEFAULT_STORE
    with _DEFAULT_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = RelationshipStore()
        return _DEFAULT_STORE


def configure_default_relationship_store(store: RelationshipStore | None) -> None:
    global _DEFAULT_STORE
    with _DEFAULT_LOCK:
        _DEFAULT_STORE = store


def mood_bias() -> str:
    """Compact read-out of how today's persistent mood should colour behaviour."""
    try:
        from aya.core.state import StateManager

        emotions = dict(StateManager.get_instance().get().emotional_state or {})
    except Exception:  # noqa: BLE001
        emotions = {}
    happiness = _clamp(float(emotions.get("happiness", 0.6)))
    calm = _clamp(float(emotions.get("calm", 0.6)))
    parts = {
        "warmth": round(0.5 + happiness * 0.5, 3),
        "patience": round(0.4 + calm * 0.6, 3),
        "playfulness": round(0.2 + max(0.0, happiness - 0.4), 3),
    }
    return " ".join(f"{name}={value}" for name, value in parts.items())


__all__ = [
    "DEFAULT_RELATIONS_PATH",
    "RelationshipStore",
    "configure_default_relationship_store",
    "get_default_relationship_store",
    "mood_bias",
]
