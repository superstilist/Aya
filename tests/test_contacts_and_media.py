"""Contact store format, alias resolution and media inventory."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


# --------------------------------------------------------------- contacts
@pytest.fixture()
def contact_store(tmp_path: Path, monkeypatch):
    import aya.telegram.contacts as contacts_mod
    from aya.telegram.contacts import ContactStore

    store = ContactStore(tmp_path / "contacts.json")
    monkeypatch.setattr(contacts_mod, "_DEFAULT_STORE", store)
    return store


def test_contact_record_has_the_documented_shape(contact_store) -> None:
    record = contact_store.ensure(
        7096602572,
        chat_id=7096602572,
        username="mrkrev3tka",
        display_name="Mr. Krevetka",
    )
    for key in (
        "user_id", "chat_id", "username", "names", "aliases", "kind",
        "is_owner", "is_bot", "blocked", "calls_blocked", "relationship",
        "stats", "notes", "tags", "updated_at",
    ):
        assert key in record, key
    assert record["names"]["first"] == "Mr."
    assert record["names"]["last"] == "Krevetka"
    assert record["names"]["display"] == "Mr. Krevetka"
    # Full name and its parts become aliases automatically.
    assert "Mr. Krevetka" in record["aliases"]
    assert "Krevetka" in record["aliases"]


def test_contact_store_persists_across_instances(contact_store, tmp_path: Path) -> None:
    from aya.telegram.contacts import ContactStore

    contact_store.ensure(5, display_name="Friend", username="friend")
    contact_store.add_alias(5, "друг")
    reloaded = ContactStore(tmp_path / "contacts.json").get(5)
    assert reloaded is not None
    assert "друг" in reloaded["aliases"]


def test_alias_makes_a_nickname_resolve(contact_store) -> None:
    contact_store.ensure(55, display_name="Mr. Krevetka", username="mrkrev3tka")
    contact_store.ensure(56, display_name="Liza", username="krvetka")

    # Before the alias, "Саша" matches nothing.
    assert contact_store.search("Саша") == []

    contact_store.add_alias(55, "Саша")
    hits = contact_store.search("Саша")
    assert hits, "alias should make the nickname resolve"
    assert hits[0]["user_id"] == 55


def test_cyrillic_and_latin_spellings_match(contact_store) -> None:
    """'саша' must find 'Sasha' without an explicit alias."""
    contact_store.ensure(61, display_name="Sasha")
    hits = contact_store.search("саша")
    assert hits and hits[0]["user_id"] == 61


def test_activity_counters_and_relationship(contact_store) -> None:
    contact_store.ensure(77, display_name="Friend")
    contact_store.note_activity(77, message=True)
    contact_store.note_activity(77, message=True)
    contact_store.note_activity(77, call=True)
    contact_store.set_relationship(77, relationship_type="friend", closeness=0.7, trust=0.8)

    record = contact_store.get(77)
    assert record["stats"]["messages"] == 2
    assert record["stats"]["calls"] == 1
    assert record["relationship"]["closeness"] == 0.7
    assert record["relationship"]["type"] == "friend"


def test_relationship_values_are_clamped(contact_store) -> None:
    contact_store.ensure(88, display_name="X")
    contact_store.set_relationship(88, closeness=5.0, trust=-3.0)
    record = contact_store.get(88)
    assert record["relationship"]["closeness"] == 1.0
    assert record["relationship"]["trust"] == 0.0


def test_notes_and_call_block(contact_store) -> None:
    contact_store.ensure(99, display_name="Y")
    contact_store.set_note(99, "prefers voice messages")
    contact_store.mark_calls_blocked(99, True)
    record = contact_store.get(99)
    assert record["notes"] == "prefers voice messages"
    assert record["calls_blocked"] is True


def test_alias_list_is_bounded_and_deduplicated(contact_store) -> None:
    contact_store.ensure(11, display_name="Z")
    for index in range(40):
        contact_store.add_alias(11, f"alias{index}")
    contact_store.add_alias(11, "Alias1")  # duplicate, different case
    aliases = contact_store.get(11)["aliases"]
    assert len(aliases) <= 20
    assert len({a.casefold() for a in aliases}) == len(aliases)


# --------------------------------------------------------- media inventory
def test_media_inventory_lists_vault_items(tmp_path: Path, monkeypatch) -> None:
    from aya.media import inventory as inventory_mod
    from aya.media.inventory import inventory
    from aya.media.vault import MediaVault

    vault = MediaVault(tmp_path / "vault")
    # Two real files so the vault can copy and index them.
    from PIL import Image

    for index, name in enumerate(("one.png", "two.png")):
        Image.new("RGB", (8, 8), (10 + index * 50, 20, 30)).save(tmp_path / name)
    vault.save_media(tmp_path / "one.png", kind="image", caption="first")
    vault.save_media(tmp_path / "two.png", kind="image", caption="second")

    monkeypatch.setattr(
        "aya.media.vault.get_default_media_vault", lambda: vault
    )
    data = inventory(limit=10, include_disk=False)
    assert data["total"] == 2
    assert data["by_kind"]["image"] == 2
    assert data["total_size"].endswith(("B", "KB", "MB"))
    assert {row["caption"] for row in data["items"]} == {"first", "second"}
    assert all(row["source"] == "vault" for row in data["items"])
    assert all(row["created_at_human"] for row in data["items"])


def test_media_inventory_finds_unindexed_files(tmp_path: Path, monkeypatch) -> None:
    """A file dropped on disk must still show up."""
    from aya.media.inventory import inventory
    from aya.media.vault import MediaVault

    vault = MediaVault(tmp_path / "vault")
    images = vault.vault_dir / "images"
    images.mkdir(parents=True, exist_ok=True)
    (images / "stray.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

    monkeypatch.setattr(
        "aya.media.vault.get_default_media_vault", lambda: vault
    )
    data = inventory(limit=10, include_disk=True)
    assert data["total"] == 1
    assert data["items"][0]["source"] == "disk"
    assert data["items"][0]["kind"] == "image"


def test_media_inventory_tool_returns_json(tmp_path: Path, monkeypatch) -> None:
    import asyncio

    from aya.media.vault import MediaVault
    from aya.tools.runtime import MediaInventory

    vault = MediaVault(tmp_path / "vault")
    monkeypatch.setattr(
        "aya.media.vault.get_default_media_vault", lambda: vault
    )
    result = asyncio.run(MediaInventory().run({"limit": 5}))
    assert result.success, result.error
    payload = json.loads(result.output)
    assert "items" in payload and "by_kind" in payload
