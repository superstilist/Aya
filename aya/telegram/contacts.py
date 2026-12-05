"""Dedicated Telegram contact store: one clean record per person.

Chats are a side effect of messaging; a *contact* is a person Aya knows. This
store keeps them separate so identity, aliases and relationship state live in
one predictable place instead of being spread across chat metadata and the
relationship file.

Schema (``data/telegram_contacts.json``)::

    {
      "version": 1,
      "contacts": {
        "7096602572": {
          "user_id": 7096602572,
          "chat_id": 7096602572,
          "username": "mrkrev3tka",
          "names": {"first": "Mr.", "last": "Krevetka", "display": "Mr. Krevetka"},
          "aliases": ["sasha", "krevetka", "крветка"],
          "kind": "private",
          "is_owner": false,
          "is_bot": false,
          "blocked": false,
          "calls_blocked": false,
          "relationship": {"type": "friend", "closeness": 0.29, "trust": 0.39},
          "stats": {
            "messages": 45, "calls": 2,
            "first_seen_at": 0.0, "last_seen_at": 0.0, "last_call_at": 0.0
          },
          "notes": "",
          "tags": [],
          "updated_at": 0.0
        }
      }
    }

Aliases are what make spoken names resolve: a person can be called "sasha",
"саша" and "krvetka" and all of them point at the same record.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONTACTS_PATH = _PROJECT_ROOT / "data" / "telegram_contacts.json"

_MAX_ALIASES = 20
_MAX_REFERENCE_ACTORS = 128
_REFERENCE_TTL = 24 * 60 * 60
_DEFAULT_STORE: "ContactStore | None" = None
_DEFAULT_LOCK = threading.RLock()


def _tokens(value: str) -> list[str]:
    return [t for t in re.split(r"[^\w]+", str(value or "").casefold()) if t]


# Cyrillic and Latin spellings of the same name are the same person ("Саша" /
# "Sasha"). Normalise to a rough Latin skeleton before comparing tokens.
_TRANSLIT = str.maketrans(
    {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
        "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
        "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
        "і": "i", "ї": "i", "є": "e", "ґ": "g",
    }
)


def _skeleton(value: str) -> str:
    """Rough Latin form of a name, for cross-alphabet comparison."""
    return str(value or "").casefold().translate(_TRANSLIT)


def _empty_contact(user_id: int, chat_id: int = 0) -> dict[str, Any]:
    return {
        "user_id": int(user_id),
        "chat_id": int(chat_id or user_id),
        "username": "",
        "names": {"first": "", "last": "", "display": ""},
        "aliases": [],
        "kind": "private",
        "is_owner": False,
        "is_bot": False,
        "blocked": False,
        "calls_blocked": False,
        "relationship": {"type": "acquaintance", "closeness": 0.2, "trust": 0.3},
        "stats": {
            "messages": 0,
            "calls": 0,
            "first_seen_at": 0.0,
            "last_seen_at": 0.0,
            "last_call_at": 0.0,
        },
        "notes": "",
        "tags": [],
        "updated_at": 0.0,
    }


def _merge_aliases(existing: list[str], extra: list[str]) -> list[str]:
    """Keep aliases unique and ordered, newest last, bounded in size."""
    seen: set[str] = set()
    out: list[str] = []
    for value in [*existing, *extra]:
        clean = str(value or "").strip()
        key = clean.casefold()
        if not clean or key in seen:
            continue
        seen.add(key)
        out.append(clean)
    return out[-_MAX_ALIASES:]


class ContactStore:
    """Versioned, atomically written contact records."""

    def __init__(self, path: str | Path = DEFAULT_CONTACTS_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data = self._read()

    # ------------------------------------------------------------- storage
    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"version": 1, "contacts": {}}
        if not isinstance(raw, dict):
            return {"version": 1, "contacts": {}}
        contacts = raw.get("contacts")
        if not isinstance(contacts, dict):
            contacts = {}
        clean = {
            str(key): dict(value)
            for key, value in contacts.items()
            if isinstance(value, dict)
        }
        # Learning is additive: old v1 contacts/aliases and unknown metadata stay
        # intact. Learned nicknames are separate from manually authored aliases.
        result = {**raw, "version": raw.get("version", 1), "contacts": clean}
        result["alias_learning"] = self._clean_learning(raw.get("alias_learning"))
        return result

    @staticmethod
    def _clean_learning(raw: Any) -> dict[str, Any]:
        """Bound durable requester state; discard expired pending references."""
        actors = raw.get("actors", {}) if isinstance(raw, dict) else {}
        if not isinstance(actors, dict):
            actors = {}
        clean: dict[str, Any] = {}
        now = time.time()
        for key, value in actors.items():
            if not re.fullmatch(r"-?\d{1,20}", str(key)) or not isinstance(value, dict):
                continue
            try:
                updated = float(value.get("updated_at") or 0)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(updated):
                continue
            aliases = []
            rows = value.get("aliases")
            for row in rows[-_MAX_ALIASES:] if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                alias = row.get("alias")
                uid = row.get("user_id")
                source = row.get("source_reference")
                if (isinstance(alias, str) and 0 < len(alias) <= 64
                        and isinstance(uid, int) and uid > 0
                        and isinstance(source, str) and len(source) <= 64):
                    aliases.append({
                        "alias": alias, "user_id": uid, "source_reference": source,
                    })
            reference = value.get("reference")
            if isinstance(reference, dict):
                try:
                    age = now - float(reference.get("updated_at") or 0)
                except (ValueError, TypeError):
                    age = float("inf")
                if not math.isfinite(age) or not 0 <= age <= _REFERENCE_TTL:
                    reference = None
                elif not all(
                    isinstance(reference.get(field), str)
                    and len(reference[field]) <= 64
                    for field in ("reference_id", "alias", "target")
                ):
                    reference = None
                else:
                    reference = {
                        field: reference.get(field)
                        for field in (
                            "reference_id", "source_reference", "alias", "target", "pending", "updated_at",
                        )
                    }
            else:
                reference = None
            clean[str(int(key))] = {
                "aliases": aliases, "reference": reference, "updated_at": updated,
            }
        recent = sorted(clean, key=lambda key: clean[key]["updated_at"], reverse=True)
        return {"actors": {key: clean[key] for key in recent[:_MAX_REFERENCE_ACTORS]}}

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(
            dir=self.path.parent, prefix="tmp_contacts_", suffix=".json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self._data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.path)
        finally:
            try:
                os.unlink(temp_path)
            except OSError:
                pass

    def _refresh(self) -> None:
        """Pick up writes from the other process (API vs Telegram)."""
        self._data = self._read()

    # -------------------------------------------------------------- access
    def get(self, user_id: int | str) -> dict[str, Any] | None:
        with self._lock:
            self._refresh()
            row = self._data["contacts"].get(str(int(user_id)))
            return dict(row) if isinstance(row, dict) else None

    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            self._refresh()
            return [dict(row) for row in self._data["contacts"].values()]

    def ensure(
        self,
        user_id: int,
        *,
        chat_id: int = 0,
        username: str = "",
        display_name: str = "",
        is_owner: bool = False,
        aliases: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create or update one contact, returning the stored record."""
        key = str(int(user_id))
        with self._lock:
            self._refresh()
            contact = self._data["contacts"].get(key)
            if not isinstance(contact, dict):
                contact = _empty_contact(user_id, chat_id)
                self._data["contacts"][key] = contact
            if chat_id:
                contact["chat_id"] = int(chat_id)
            uname = str(username or "").lstrip("@").strip()
            if uname:
                contact["username"] = uname
            display = str(display_name or "").strip()
            if display:
                parts = display.split()
                contact["names"] = {
                    "first": parts[0] if parts else "",
                    "last": " ".join(parts[1:]) if len(parts) > 1 else "",
                    "display": display,
                }
                # The full name and its parts are all usable aliases.
                extra = [display, *parts]
            else:
                extra = []
            if aliases:
                extra.extend(aliases)
            contact["aliases"] = _merge_aliases(contact.get("aliases") or [], extra)
            if is_owner:
                contact["is_owner"] = True
                rel = contact.setdefault("relationship", {})
                rel["type"] = "owner"
                rel["closeness"] = max(float(rel.get("closeness") or 0), 0.9)
                rel["trust"] = max(float(rel.get("trust") or 0), 0.9)
            contact["updated_at"] = time.time()
            self._write()
            return dict(contact)

    def add_alias(self, user_id: int, alias: str) -> dict[str, Any] | None:
        """Teach Aya another name for this person ("Саша", "креветка")."""
        key = str(int(user_id))
        with self._lock:
            self._refresh()
            contact = self._data["contacts"].get(key)
            if not isinstance(contact, dict):
                return None
            contact["aliases"] = _merge_aliases(contact.get("aliases") or [], [alias])
            contact["updated_at"] = time.time()
            self._write()
            return dict(contact)

    def set_relationship(
        self,
        user_id: int,
        *,
        relationship_type: str = "",
        closeness: float | None = None,
        trust: float | None = None,
    ) -> dict[str, Any] | None:
        key = str(int(user_id))
        with self._lock:
            self._refresh()
            contact = self._data["contacts"].get(key)
            if not isinstance(contact, dict):
                return None
            rel = contact.setdefault("relationship", {})
            if relationship_type:
                rel["type"] = str(relationship_type)
            if closeness is not None:
                rel["closeness"] = max(0.0, min(1.0, float(closeness)))
            if trust is not None:
                rel["trust"] = max(0.0, min(1.0, float(trust)))
            contact["updated_at"] = time.time()
            self._write()
            return dict(contact)

    def note_activity(
        self,
        user_id: int,
        *,
        message: bool = False,
        call: bool = False,
        at: float | None = None,
    ) -> None:
        """Bump message/call counters and the last-seen timestamps."""
        key = str(int(user_id))
        now = float(at or time.time())
        with self._lock:
            self._refresh()
            contact = self._data["contacts"].get(key)
            if not isinstance(contact, dict):
                return
            stats = contact.setdefault("stats", {})
            if message:
                stats["messages"] = int(stats.get("messages") or 0) + 1
                stats["last_seen_at"] = now
            if call:
                stats["calls"] = int(stats.get("calls") or 0) + 1
                stats["last_call_at"] = now
                stats["last_seen_at"] = now
            if not stats.get("first_seen_at"):
                stats["first_seen_at"] = now
            contact["updated_at"] = now
            self._write()

    def mark_calls_blocked(self, user_id: int, blocked: bool = True) -> None:
        key = str(int(user_id))
        with self._lock:
            self._refresh()
            contact = self._data["contacts"].get(key)
            if not isinstance(contact, dict):
                return
            contact["calls_blocked"] = bool(blocked)
            contact["updated_at"] = time.time()
            self._write()

    def set_note(self, user_id: int, note: str) -> dict[str, Any] | None:
        """Attach a durable free-text note to a contact."""
        key = str(int(user_id))
        with self._lock:
            self._refresh()
            contact = self._data["contacts"].get(key)
            if not isinstance(contact, dict):
                return None
            contact["notes"] = str(note or "").strip()[:1000]
            contact["updated_at"] = time.time()
            self._write()
            return dict(contact)

    def note_stats(
        self,
        user_id: int,
        *,
        messages: int | None = None,
        calls: int | None = None,
        first_seen_at: float | None = None,
        last_seen_at: float | None = None,
        last_call_at: float | None = None,
    ) -> None:
        """Set absolute counters (used when importing existing history)."""
        key = str(int(user_id))
        with self._lock:
            self._refresh()
            contact = self._data["contacts"].get(key)
            if not isinstance(contact, dict):
                return
            stats = contact.setdefault("stats", {})
            if messages is not None:
                stats["messages"] = max(0, int(messages))
            if calls is not None:
                stats["calls"] = max(0, int(calls))
            if first_seen_at is not None:
                stats["first_seen_at"] = float(first_seen_at)
            if last_seen_at is not None:
                stats["last_seen_at"] = float(last_seen_at)
            if last_call_at is not None:
                stats["last_call_at"] = float(last_call_at)
            contact["updated_at"] = time.time()
            self._write()

    # ----------------------------------------------- requester alias learning
    def get_contact_reference(self, actor_chat_id: int) -> dict[str, Any] | None:
        """Return this requester's recent reference, never another chat's state."""
        with self._lock:
            self._refresh()
            actor = self._data.get("alias_learning", {}).get("actors", {}).get(
                str(int(actor_chat_id)), {}
            )
            reference = actor.get("reference")
            return copy.deepcopy(reference) if isinstance(reference, dict) else None

    def observe_contact_reference(
        self,
        actor_chat_id: int,
        *,
        target: str,
        alias: str = "",
        correction: bool = False,
        expected_reference_id: str = "",
    ) -> dict[str, Any] | None:
        """Stage a parser-validated request. This does not teach any alias.

        Corrections retain the original nickname/provenance, with a fresh turn
        token to reject stale async results. A verified
        resolution must later commit the *current* target, not a previous one.
        This low-level API is intended for :mod:`alias_learning` only.
        """
        actor_key = str(int(actor_chat_id))
        if actor_key == "0" or not target or len(target) > 64 or len(alias) > 64:
            return None
        with self._lock:
            self._refresh()
            actors = self._data.setdefault("alias_learning", {}).setdefault("actors", {})
            actor = actors.setdefault(actor_key, {"aliases": []})
            previous = actor.get("reference")
            if correction:
                if (not isinstance(previous, dict)
                        or previous.get("reference_id") != expected_reference_id):
                    return None
                reference = dict(previous)
                reference["target"] = target
                reference["reference_id"] = uuid.uuid4().hex
            else:
                token = uuid.uuid4().hex
                reference = {
                    "reference_id": token,
                    "source_reference": token,
                    "alias": alias,
                    "target": target,
                }
            now = time.time()
            reference.update(pending=True, updated_at=now)
            actor.update(reference=reference, updated_at=now)
            self._data["alias_learning"] = self._clean_learning(self._data["alias_learning"])
            self._write()
            return copy.deepcopy(reference)

    def clear_contact_reference(self, actor_chat_id: int) -> None:
        """An unrelated user turn closes the correction window (aliases stay)."""
        with self._lock:
            self._refresh()
            actor = self._data.get("alias_learning", {}).get("actors", {}).get(
                str(int(actor_chat_id))
            )
            if actor and actor.get("reference"):
                actor["reference"] = None
                self._write()

    def learned_aliases(self, actor_chat_id: int, user_id: int) -> list[str]:
        """Only auto-learned nicknames owned by this requester, not manual ones."""
        with self._lock:
            self._refresh()
            actor = self._data.get("alias_learning", {}).get("actors", {}).get(
                str(int(actor_chat_id)), {}
            )
            return [row["alias"] for row in actor.get("aliases", [])
                    if row["user_id"] == int(user_id)]

    def commit_contact_reference(
        self,
        actor_chat_id: int,
        user_id: int,
        *,
        chat_id: int,
        expected_reference_id: str,
        expected_target: str,
        target_alias: str = "",
        name: str = "",
        username: str = "",
    ) -> dict[str, Any] | None:
        """Atomically commit a runtime-verified reference and its provenance.

        Auto aliases are scoped to the actor and kept OUT of the legacy manual
        ``contact['aliases']`` list. Repointing can therefore never delete manual
        aliases, imported aliases, display names or username identities. No
        learning is possible without a staged reference. The caller must already
        have validated the user/chat identity and matched expected_target.
        """
        uid = int(user_id)
        cid = int(chat_id)
        if uid <= 0 or cid <= 0 or 777000 in {uid, cid}:
            return None
        with self._lock:
            self._refresh()
            actor = self._data.get("alias_learning", {}).get("actors", {}).get(
                str(int(actor_chat_id)), {}
            )
            reference = actor.get("reference")
            if (not isinstance(reference, dict) or not reference.get("pending")
                    or reference.get("reference_id") != expected_reference_id
                    or reference.get("target") != expected_target):
                return None
            contact = self._data["contacts"].get(str(uid))
            if not isinstance(contact, dict):
                contact = _empty_contact(uid, cid)
                self._data["contacts"][str(uid)] = contact
            contact["chat_id"] = cid
            if username:
                contact["username"] = str(username).strip().lstrip("@")
            if name:
                parts = str(name).strip().split()
                contact["names"] = {
                    "first": parts[0] if parts else "",
                    "last": " ".join(parts[1:]), "display": " ".join(parts),
                }
            # Remove only auto mappings created by this actor/reference. When a
            # correction follows a successful (but unintended) action, the old
            # nickname must not remain attached to the wrong person.
            source = reference.get("source_reference") or expected_reference_id
            rows = [row for row in actor.get("aliases", [])
                    if row["source_reference"] != source]
            for alias in (reference.get("alias") or "", target_alias):
                if not alias or len(alias) > 64:
                    continue
                rows = [row for row in rows if row["alias"].casefold() != alias.casefold()]
                rows.append({
                    "alias": alias, "user_id": uid,
                    "source_reference": source,
                })
            actor["aliases"] = rows[-_MAX_ALIASES:]
            now = time.time()
            reference.update(pending=False, updated_at=now)
            actor["updated_at"] = now
            contact["updated_at"] = now
            self._write()
            return copy.deepcopy(contact)

    # ------------------------------------------------------------- searching
    def search(
        self, query: str, *, limit: int = 5, actor_chat_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Rank contacts by how well a spoken name matches, aliases included."""
        needle = str(query or "").strip().casefold()
        if not needle:
            return []
        # Addresses are not names. Never use alias/token/transliteration scores
        # to redirect an explicit @username or numeric Telegram ID.
        with self._lock:
            self._refresh()
            contacts = copy.deepcopy(list(self._data["contacts"].values()))
            actor = self._data.get("alias_learning", {}).get("actors", {}).get(
                str(int(actor_chat_id)) if actor_chat_id is not None else "", {}
            )
            learned = copy.deepcopy(actor.get("aliases", []))
        if needle.startswith("@"):
            return [row for row in contacts if str(row.get("username") or "").lstrip("@").casefold()
                    == needle[1:]][:max(1, int(limit))]
        if re.fullmatch(r"-?\d+", needle):
            return [row for row in contacts
                    if int(needle) in {row.get("user_id"), row.get("chat_id")}][:max(1, int(limit))]
        needle_tokens = _tokens(needle)
        scored: list[tuple[int, dict[str, Any]]] = []
        for contact in contacts:
            scoped = [row["alias"] for row in learned if row["user_id"] == contact.get("user_id")]
            ranked = {**contact, "aliases": [*(contact.get("aliases") or []), *scoped]}
            score = self._score(needle, needle_tokens, ranked)
            if any(alias.casefold() == needle for alias in scoped):
                score = 110  # a correction wins over another person's display name
            if score:
                scored.append((score, contact))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [contact for _score, contact in scored[: max(1, int(limit))]]

    @staticmethod
    def _score(needle: str, needle_tokens: list[str], contact: dict[str, Any]) -> int:
        username = str(contact.get("username") or "").casefold()
        display = str((contact.get("names") or {}).get("display") or "").casefold()
        aliases = [str(a).casefold() for a in contact.get("aliases") or []]
        if username and username == needle:
            return 100
        if display and display == needle:
            return 100
        if needle in aliases:
            return 95
        hay_tokens: list[str] = []
        for value in [display, username, *aliases]:
            hay_tokens.extend(_tokens(value))
        if not hay_tokens:
            return 0
        # Cross-alphabet comparison: "саша" must find "sasha".
        needle_skel = _skeleton(needle)
        hay_skel = [_skeleton(tok) for tok in hay_tokens]
        score = 0
        for token in needle_tokens:
            token_skel = _skeleton(token)
            if token in hay_tokens or (token_skel and token_skel in hay_skel):
                score += 30
            elif len(token) >= 4 and any(
                tok.startswith(token) or token.startswith(tok)
                or (token_skel and skel.startswith(token_skel))
                for tok, skel in zip(hay_tokens, hay_skel)
            ):
                score += 12
        return score


def get_default_contact_store() -> ContactStore:
    """Process-wide contact store shared by the resolver and the tools."""
    global _DEFAULT_STORE
    with _DEFAULT_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = ContactStore()
        return _DEFAULT_STORE


def configure_default_contact_store(store: ContactStore | None) -> None:
    """Replace the process-wide store (tests, or a custom data directory)."""
    global _DEFAULT_STORE
    with _DEFAULT_LOCK:
        _DEFAULT_STORE = store


__all__ = [
    "ContactStore",
    "DEFAULT_CONTACTS_PATH",
    "configure_default_contact_store",
    "get_default_contact_store",
]
