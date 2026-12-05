"""Tests for media helpers and tool registration."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

from aya.media import MediaError, detect_kind, process
from aya.api.routes.inference import _generation_options, _unconfirmed_deletions
from aya.api.helpers import _telegram_tool_is_allowed
from aya.telegram.autoreply import media_file_id
from aya.tools.runtime import build_registry


def test_detect_kind() -> None:
    assert detect_kind("photo.PNG") == "image"
    assert detect_kind("clip.gif") == "gif"
    assert detect_kind("pack.webp") == "sticker"
    assert detect_kind("anim.tgs") == "sticker"
    assert detect_kind("note.ogg") == "audio"
    assert detect_kind("clip.mp4") == "video"
    assert detect_kind("file.txt") == "unknown"


def test_process_image(tmp_path: Path, monkeypatch) -> None:
    from PIL import Image
    import aya.media.processor as processor

    monkeypatch.setattr(processor, "image_caption", lambda path, context="": "")
    path = tmp_path / "pixel.png"
    Image.new("RGB", (8, 4), (12, 34, 56)).save(path)
    result = processor.process(path)
    assert result["kind"] == "image"
    assert result["size"] == [8, 4]
    assert len(result["dominant_rgb"]) == 3


def test_process_missing_file(tmp_path: Path) -> None:
    try:
        process(tmp_path / "missing.jpg")
    except MediaError:
        return
    raise AssertionError("MediaError was not raised")


def test_animated_sticker_info(tmp_path: Path) -> None:

    import gzip
    import json

    from aya.media import sticker_info

    path = tmp_path / "anim.tgs"
    payload = {"w": 512, "h": 512, "fr": 30, "op": 60, "nm": "wave", "layers": [1, 2, 3]}
    with gzip.open(path, "wt", encoding="utf-8") as stream:
        json.dump(payload, stream)
    info = sticker_info(path)
    assert info["format"] == "lottie"
    assert info["layers"] == 3
    assert info["name"] == "wave"


def test_lottie_is_prerendered_before_caption(tmp_path: Path, monkeypatch) -> None:
    import gzip
    import json

    import aya.media.processor as processor

    monkeypatch.setattr(
        processor, "image_caption", lambda path, context="": "a red square on white"
    )
    monkeypatch.setattr(
        processor,
        "lottie_previews",
        lambda path, *, max_frames=2, context="": [
            {"frame": 0, "caption": "a red square on white"}
        ],
    )
    path = tmp_path / "rect.tgs"
    payload = {
        "v": "5.7.4", "fr": 30, "ip": 0, "op": 60, "w": 128, "h": 128,
        "nm": "rect", "ddd": 0, "assets": [],
        "layers": [{
            "ddd": 0, "ind": 1, "ty": 4, "nm": "box", "sr": 1,
            "ks": {
                "o": {"a": 0, "k": 100}, "r": {"a": 0, "k": 0},
                "p": {"a": 0, "k": [64, 64, 0]}, "a": {"a": 0, "k": [0, 0, 0]},
                "s": {"a": 0, "k": [100, 100, 100]},
            },
            "ao": 0,
            "shapes": [{
                "ty": "gr", "nm": "group",
                "it": [
                    {"ty": "rc", "d": 1, "s": {"a": 0, "k": [80, 80]},
                     "p": {"a": 0, "k": [0, 0]}, "r": {"a": 0, "k": 0}, "nm": "r"},
                    {"ty": "fl", "c": {"a": 0, "k": [1, 0, 0, 1]},
                     "o": {"a": 0, "k": 100}, "r": 1, "nm": "fill"},
                    {"ty": "tr", "p": {"a": 0, "k": [0, 0]},
                     "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]},
                     "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}},
                ],
            }],
            "ip": 0, "op": 60, "st": 0, "bm": 0,
        }],
    }
    with gzip.open(path, "wt", encoding="utf-8") as stream:
        json.dump(payload, stream)
    result = processor.process(path)
    assert result["kind"] == "sticker"
    assert result.get("previews")
    assert any(item.get("caption") for item in result["previews"])


def test_telegram_media_file_id() -> None:
    photo = {
        "content": {
            "@type": "messagePhoto",
            "photo": {"sizes": [{"photo": {"id": 7}}, {"photo": {"id": 9}}]},
        }
    }
    assert media_file_id(photo) == (9, "image")
    voice = {"content": {"@type": "messageVoice", "voice": {"voice": {"id": 42}}}}
    assert media_file_id(voice) == (42, "voice")
    animation = {
        "content": {
            "@type": "messageAnimation",
            "animation": {"animation": {"id": 11}},
        }
    }
    assert media_file_id(animation) == (11, "gif")
    sticker = {
        "content": {"@type": "messageSticker", "sticker": {"sticker": {"id": 12}}}
    }
    assert media_file_id(sticker) == (12, "sticker")
    animated_emoji = {
        "content": {
            "@type": "messageAnimatedEmoji",
            "animated_emoji": {"sticker": {"sticker": {"id": 13}}},
        }
    }
    assert media_file_id(animated_emoji) == (13, "sticker")
    assert media_file_id({"content": {"@type": "messageText"}}) is None


def test_process_gif(tmp_path: Path, monkeypatch) -> None:
    from PIL import Image
    import aya.media.processor as processor

    monkeypatch.setattr(processor, "image_caption", lambda path, context="": "a waving cat")
    path = tmp_path / "wave.gif"
    Image.new("RGB", (16, 16), "blue").save(path, save_all=True, duration=100, loop=0)
    result = processor.process(path)
    assert result["kind"] == "gif"
    assert result.get("caption") == "a waving cat"


def test_mp4_animation_is_rendered_before_caption(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    import aya.media.processor as processor

    monkeypatch.setattr(processor, "image_caption", lambda path, context="": "a cat playing drums")
    path = tmp_path / "anim.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", "color=c=green:s=64x64:d=1", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )
    result = processor.process(path, kind="gif")
    assert result["kind"] in {"gif", "video"}
    assert result.get("caption") == "a cat playing drums" or result.get("frame_caption") == "a cat playing drums"


def test_video_caption_analyzes_multiple_frames(tmp_path: Path, monkeypatch) -> None:
    from PIL import Image
    import aya.media.processor as processor

    path = tmp_path / "clip.mp4"
    path.write_bytes(b"video")
    monkeypatch.setattr(
        processor,
        "video_info",
        lambda path: {"duration": 4.0, "has_audio": False},
    )
    timestamps: list[float] = []

    def fake_frame(path, *, extract_audio, ss=1.0):
        timestamps.append(ss)
        frame = tmp_path / f"frame-{len(timestamps)}.png"
        Image.new("RGB", (16, 16), "red").save(frame)
        return frame

    seen: list[tuple[tuple[int, int], str]] = []

    def fake_caption(sheet, context=""):
        with Image.open(sheet) as image:
            seen.append((image.size, context))
        return "subject moves, then reacts"

    monkeypatch.setattr(processor, "_ffmpeg_to_temp", fake_frame)
    monkeypatch.setattr(processor, "image_caption", fake_caption)
    result = processor.process(path, context="user: What happens?")

    assert len(timestamps) == 4
    assert timestamps == [0.5, 1.5, 2.5, 3.5]
    assert result["frames_analyzed"] == 4
    assert result["frame_caption"] == "subject moves, then reacts"
    assert seen == [((960, 596), "user: What happens?")]


def test_kind_mismatch_is_corrected(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    import aya.media.processor as processor

    monkeypatch.setattr(processor, "image_caption", lambda path, context="": "frame")
    path = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", "color=c=blue:s=32x32:d=1", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )
    result = processor.process(path, kind="image")
    assert result["kind"] == "video"


def test_prepare_visual_image_and_gif_need_no_caption_call(
    tmp_path: Path, monkeypatch
) -> None:
    from PIL import Image
    import aya.media.processor as processor

    def fail_caption(*args, **kwargs):
        raise AssertionError("image_caption should not be called by prepare_visual")

    monkeypatch.setattr(processor, "image_caption", fail_caption)

    photo = tmp_path / "photo.png"
    Image.new("RGB", (12, 8), "red").save(photo)
    photo_payload = processor.prepare_visual(photo, kind="image")
    assert photo_payload["kind"] == "image"
    assert photo_payload["data_url"].startswith("data:image/png;base64,")

    gif = tmp_path / "wave.gif"
    frames = [Image.new("RGB", (16, 16), c) for c in ("red", "green", "blue")]
    frames[0].save(gif, save_all=True, append_images=frames[1:], duration=100, loop=0)
    gif_payload = processor.prepare_visual(gif, kind="gif")
    assert gif_payload["kind"] == "gif"
    assert gif_payload["frames"] == 3
    assert gif_payload["data_url"].startswith("data:image/png;base64,")


def test_prepare_media_for_gif_attaches_image_url_to_batch(
    tmp_path: Path, monkeypatch
) -> None:
    import aya.media

    from aya.media.vault import MediaVault
    from test_telegram_responder import build_responder

    vault = MediaVault(tmp_path / "vault")
    monkeypatch.setattr(
        "aya.media.vault.get_default_media_vault", lambda: vault
    )
    responder, client, _ = build_responder(tmp_path)
    client.download_path = tmp_path / "anim.mp4"
    client.download_path.write_bytes(b"mp4")
    captured: list[list[dict]] = []
    responder.respond = lambda chat_id, content: (captured.append(content), "ok")[1]

    monkeypatch.setattr(
        aya.media,
        "prepare_visual",
        lambda path, kind="auto": {
            "kind": "gif",
            "duration": 1.2,
            "frames": 4,
            "data_url": "data:image/png;base64,AAAA",
        },
    )
    prepared = responder._prepare_media(1, "gif")
    assert prepared["note"].startswith("[GIF 1.2s]")
    assert prepared["note"].split()[-1].startswith("gif_")
    assert prepared["image_url"] == "data:image/png;base64,AAAA"

    responder._process_batch(
        10,
        [
            {
                "message": {"id": 1, "date": 1000},
                "sender": "Friend",
                "text": prepared["note"],
                "image_url": prepared["image_url"],
            }
        ],
    )
    assert captured
    assert any(part.get("type") == "image_url" for part in captured[0])
    assert captured[0][1]["image_url"]["url"] == "data:image/png;base64,AAAA"
    responder.stop(timeout=2)


def test_bare_tool_calls_are_parsed() -> None:
    from aya.tools.runtime import parse_tool_calls

    assert parse_tool_calls("media_process()") == [
        {"name": "media_process", "arguments": {}}
    ]
    parsed = parse_tool_calls('agent_task({"task": "fix the test"})')
    assert parsed and parsed[0]["name"] == "agent_task"
    assert parsed[0]["arguments"]["task"] == "fix the test"
    assert parse_tool_calls("just a normal sentence (really)") is None
    shorthand = parse_tool_calls('<media_send kind="sticker" query="cat" />')
    assert shorthand == [
        {"name": "media_send", "arguments": {"kind": "sticker", "query": "cat"}}
    ]


def test_media_download_failure_is_neutral(tmp_path: Path) -> None:
    from test_telegram_responder import build_responder

    responder, _, _ = build_responder(tmp_path)
    prepared = responder._prepare_media(1, "gif")
    assert prepared["note"] == "[gif unavailable]"
    assert prepared["image_url"] is None
    responder.stop(timeout=2)


def test_tools_are_registered() -> None:
    from types import SimpleNamespace

    from aya.api.routes.inference import _allowed_tools

    registry = build_registry()
    names = registry.all()
    assert "agent_task" in names
    assert {"media", "diary", "files", "web"} <= names.keys()
    for legacy in ("media_process", "diary_delete", "file_delete", "deep_research", "diary_research"):
        assert registry.get(legacy) is not None

    app = SimpleNamespace(
        state=SimpleNamespace(
            tool_registry=registry,
            telegram_control=SimpleNamespace(is_owner=lambda user_id: user_id == 8731493650),
        )
    )
    owner_tools = _allowed_tools(app, "telegram", "telegram:8731493650").all()
    assert owner_tools.keys() == names.keys()
    public_tools = _allowed_tools(app, "telegram", "telegram:7987358570").all()
    assert public_tools.keys() == {
        "web_search", "web_fetch", "time_fetch", "weather_fetch", "deep_research",
        "media_download", "media_send", "voice_send", "image_generate", "telegram_call",
        "telegram_control",
        # Cheap, offline, read-only: a stranger may ask the time or a sum.
        "time_now", "time_since", "calculate",
        # Skill index is how anyone discovers what else exists.
        "skill",
    }


def test_image_text_overlays_text_and_saves_to_vault(tmp_path: Path, monkeypatch) -> None:
    from PIL import Image

    from aya.media.vault import MediaVault
    from aya.tools.runtime import ImageText

    source = tmp_path / "src.png"
    Image.new("RGB", (640, 400), (30, 60, 90)).save(source, format="PNG")
    vault = MediaVault(tmp_path / "vault")
    monkeypatch.setattr(
        "aya.media.vault.get_default_media_vault", lambda: vault
    )

    result = asyncio.run(
        ImageText().run({"path": str(source), "text": "жарт на картці"})
    )
    assert result.success, result.error
    payload = json.loads(result.output)
    assert payload["media_id"]
    assert Path(payload["path"]).is_file()
    assert payload["text"] == "жарт на картці"


def test_image_text_uses_cyrillic_capable_font(tmp_path: Path, monkeypatch) -> None:
    from PIL import Image, ImageFont

    from aya.tools import runtime

    font = runtime._load_cyrillic_font(30)
    assert runtime._has_cyrillic_glyphs(font)
    assert isinstance(font.path, str)
    assert Path(font.path).is_file()
    # Tofu renders every unsupported letter as the same empty box.
    assert font.getmask("Ж").getprojection() != font.getmask("Ш").getprojection()

    def reject_default_font(*args, **kwargs) -> None:
        raise AssertionError("image_text must not fall back to Pillow's default font")

    monkeypatch.setattr(ImageFont, "load_default", reject_default_font)
    source = tmp_path / "src.png"
    Image.new("RGB", (640, 400), (30, 60, 90)).save(source, format="PNG")
    output = tmp_path / "out.jpg"
    assert runtime.ImageText()._render(str(source), "Привіт, світ!", str(output))
    assert output.is_file()


def test_proactive_wait_returns_resume_request() -> None:
    from aya.tools.runtime import ProactiveWait

    result = asyncio.run(
        ProactiveWait().run(
            {"text": "check reply", "seconds": 1, "comment": "follow-up", "id": "r7"}
        )
    )
    assert result.success
    assert '"id": "r7"' in result.output
    assert '"text": "check reply"' in result.output
    assert '"comment": "follow-up"' in result.output
    assert '"time"' in result.output
    assert "What should I do" in result.output

    missing = asyncio.run(ProactiveWait().run({"seconds": 1}))
    assert not missing.success


def test_proactive_telegram_tools_require_owner_and_block_deletion() -> None:
    from types import SimpleNamespace

    app = SimpleNamespace(
        state=SimpleNamespace(
            telegram_control=SimpleNamespace(is_owner=lambda chat_id: chat_id == 10)
        )
    )
    assert not _telegram_tool_is_allowed(app, "diary_delete", 10, proactive=True)
    assert not _telegram_tool_is_allowed(app, "web_search", 20, proactive=True)
    assert _telegram_tool_is_allowed(app, "web_search", 10, proactive=True)
    assert _telegram_tool_is_allowed(app, "web_search", 20)
    assert not _telegram_tool_is_allowed(app, "diary_create_write", 20)
    owner = SimpleNamespace(
        state=SimpleNamespace(
            telegram_control=SimpleNamespace(is_owner=lambda chat_id: chat_id == 10)
        )
    )
    assert _telegram_tool_is_allowed(owner, "diary_delete", 10)


def test_telegram_send_tool_queues_owner_and_blocks_service(tmp_path: Path, monkeypatch) -> None:
    import aya.telegram.chat_store as chat_store_mod
    import aya.telegram.control as control_mod
    from aya.telegram.chat_store import TelegramChatStore
    from aya.telegram.control import TelegramControlStore
    from aya.tools.runtime import TelegramSend, configure_telegram_outbox

    control = TelegramControlStore(tmp_path / "control.json")
    control.ensure_owner(10)
    store = TelegramChatStore(tmp_path / "chats.json")
    store.upsert_chat(10, "Andrew", "private", user_id=10)
    store.upsert_chat(20, "Bob", "private", user_id=20, username="bob")
    monkeypatch.setattr(chat_store_mod, "_DEFAULT_STORE", store)
    monkeypatch.setattr(control_mod, "_DEFAULT_STORE", control)

    queued: list[dict] = []
    configure_telegram_outbox(queued.append)
    try:
        tool = TelegramSend()
        first = asyncio.run(tool.run({"target": "owner", "text": "hello"}))
        assert first.success
        assert queued[-1]["chat_id"] == 10
        assert queued[-1]["source"] == "manual"

        service = asyncio.run(tool.run({"target": "777000", "text": "hello"}))
        assert not service.success

        cooled = asyncio.run(tool.run({"target": "@bob", "text": "again"}))
        assert cooled.success
        repeat = asyncio.run(tool.run({"target": "20", "text": "again"}))
        assert repeat.success
        assert queued[-1]["chat_id"] == 20
    finally:
        configure_telegram_outbox(None)


def test_telegram_send_resolves_unknown_username(tmp_path: Path, monkeypatch) -> None:
    import aya.telegram.chat_store as chat_store_mod
    import aya.telegram.control as control_mod
    from aya.telegram.chat_store import TelegramChatStore
    from aya.telegram.control import TelegramControlStore
    from aya.tools.runtime import TelegramSend, configure_telegram_client, configure_telegram_outbox

    control = TelegramControlStore(tmp_path / "control.json")
    control.ensure_owner(10)
    store = TelegramChatStore(tmp_path / "chats.json")
    monkeypatch.setattr(chat_store_mod, "_DEFAULT_STORE", store)
    monkeypatch.setattr(control_mod, "_DEFAULT_STORE", control)

    class FakeTd:
        def call(self, request, timeout=60.0):
            if request["@type"] == "searchPublicChats":
                return {"chat_ids": [42]}
            if request["@type"] == "getChat":
                return {
                    "id": 42,
                    "title": "Mr. Krevetka",
                    "type": {"@type": "chatTypePrivate", "user_id": 42},
                }
            if request["@type"] == "getUser":
                return {
                    "id": 42,
                    "first_name": "Mr. Krevetka",
                    "usernames": {"active_usernames": ["mrkrev3tka"]},
                }
            raise AssertionError(request["@type"])

    configure_telegram_client(FakeTd())
    queued: list[dict] = []
    configure_telegram_outbox(queued.append)
    try:
        result = asyncio.run(
            TelegramSend().run({"target": "@mrkrev3tka", "text": "hi"})
        )
        assert result.success, result.error
        assert queued[-1]["chat_id"] == 42
        assert store.get(42)["username"] == "mrkrev3tka"
    finally:
        configure_telegram_outbox(None)
        configure_telegram_client(None)


def test_telegram_send_resolves_username_from_contacts(tmp_path: Path, monkeypatch) -> None:
    import aya.telegram.chat_store as chat_store_mod
    import aya.telegram.control as control_mod
    from aya.telegram.chat_store import TelegramChatStore
    from aya.telegram.control import TelegramControlStore
    from aya.tools.runtime import TelegramSend, configure_telegram_client, configure_telegram_outbox

    control = TelegramControlStore(tmp_path / "control.json")
    control.ensure_owner(10)
    store = TelegramChatStore(tmp_path / "chats.json")
    monkeypatch.setattr(chat_store_mod, "_DEFAULT_STORE", store)
    monkeypatch.setattr(control_mod, "_DEFAULT_STORE", control)

    class ContactsOnlyTd:
        def call(self, request, timeout=60.0):
            if request["@type"] == "searchPublicChats":
                return {"chat_ids": []}
            if request["@type"] == "searchContacts":
                return {"user_ids": [42]}
            if request["@type"] == "getUser":
                return {
                    "id": 42,
                    "first_name": "Darius",
                    "usernames": {"active_usernames": ["darius_danch"]},
                }
            raise AssertionError(request["@type"])

    configure_telegram_client(ContactsOnlyTd())
    queued: list[dict] = []
    configure_telegram_outbox(queued.append)
    try:
        result = asyncio.run(
            TelegramSend().run({"target": "@darius_danch", "text": "hi"})
        )
        assert result.success, result.error
        assert queued[-1]["chat_id"] == 42
        assert store.get(42)["username"] == "darius_danch"
    finally:
        configure_telegram_outbox(None)
        configure_telegram_client(None)


def test_telegram_contacts_lists_and_filters(tmp_path: Path, monkeypatch) -> None:
    import aya.telegram.chat_store as chat_store_mod
    import aya.telegram.control as control_mod
    from aya.telegram.chat_store import TelegramChatStore
    from aya.telegram.control import TelegramControlStore
    from aya.tools.runtime import TelegramContacts

    control = TelegramControlStore(tmp_path / "control.json")
    control.ensure_owner(10)
    store = TelegramChatStore(tmp_path / "chats.json")
    store.upsert_chat(777000, "Telegram", "private", user_id=777000)
    store.upsert_chat(10, "Andrew", "private", user_id=10)
    store.upsert_chat(20, "Mr. Krevetka", "private", user_id=20, username="mrkrev3tka")
    store.upsert_chat(30, "Dariys Danch", "private", user_id=30, username="darius_danch")
    monkeypatch.setattr(chat_store_mod, "_DEFAULT_STORE", store)
    monkeypatch.setattr(control_mod, "_DEFAULT_STORE", control)

    result = asyncio.run(TelegramContacts().run({}))
    assert result.success, result.error
    payload = json.loads(result.output)
    ids = [row["chat_id"] for row in payload["contacts"]]
    assert 777000 not in ids
    assert ids[0] == 10
    assert payload["contacts"][0]["is_owner"] is True
    assert payload["allow_all"] is True

    filtered = asyncio.run(TelegramContacts().run({"query": "mrkrev3tka"}))
    assert filtered.success, filtered.error
    rows = json.loads(filtered.output)["contacts"]
    assert [row["chat_id"] for row in rows] == [20]
    assert rows[0]["target"] == "@mrkrev3tka"
    assert rows[0]["allowed"] is True


def test_telegram_contacts_registered_and_documented() -> None:
    from aya.tools.runtime import filter_tool_documentation, load_tool_documentation

    registry = build_registry()
    assert registry.get("telegram_contacts") is not None
    filtered = filter_tool_documentation(
        load_tool_documentation(), {"telegram_contacts"}
    )
    assert "## telegram_contacts" in filtered
    assert "never tell superstilist you lack contacts" in filtered.lower()


def _patch_providers(monkeypatch, providers: dict) -> None:
    import aya.web_search as web_search

    monkeypatch.setattr(web_search, "_PROVIDERS", providers)


def test_web_search_merges_sources(monkeypatch) -> None:
    from aya.tools.runtime import WebSearch
    from aya.web_search import SearchHit

    async def exa(query, *, max_results=8, timeout=20.0):
        return [SearchHit(
            title="NVIDIA news", url="https://example.com", snippet="News", source="exa"
        )]

    async def wiki(query, *, max_results=5, timeout=20.0):
        return [SearchHit(
            title="NVIDIA", url="https://en.wikipedia.org/wiki/Nvidia",
            snippet="Company", source="wikipedia",
        )]

    _patch_providers(monkeypatch, {"exa": exa, "ddg": wiki})
    result = asyncio.run(WebSearch().run({"query": "NVIDIA news", "max_results": 5}))
    assert result.success, result.error
    assert "https://example.com" in result.output
    assert "https://en.wikipedia.org/wiki/Nvidia" in result.output
    assert "1. NVIDIA news" in result.output
    assert not asyncio.run(WebSearch().run({"query": "NVIDIA", "max_results": "invalid"})).success


def test_web_search_reports_source_failures(monkeypatch) -> None:
    from aya.tools.runtime import WebSearch

    async def failing(query, *, max_results=8, timeout=20.0):
        raise RuntimeError("HTTP 429")

    _patch_providers(monkeypatch, {"exa": failing, "ddg": failing, "wikipedia": failing})
    result = asyncio.run(WebSearch().run({"query": "news"}))
    assert not result.success
    assert "No search results found" in result.error
    assert "exa" in result.error
    assert "429" in result.error


def test_web_search_partial_failure_still_returns_hits(monkeypatch) -> None:
    from aya.tools.runtime import WebSearch
    from aya.web_search import SearchHit

    async def failing(query, *, max_results=8, timeout=20.0):
        raise RuntimeError("boom")

    async def good(query, *, max_results=8, timeout=20.0):
        return [SearchHit(title="Good", url="https://good.example", source="ddg")]

    _patch_providers(monkeypatch, {"exa": failing, "ddg": good})
    result = asyncio.run(WebSearch().run({"query": "news"}))
    assert result.success, result.error
    assert "https://good.example" in result.output


def test_generation_options_reject_invalid_values() -> None:
    assert _generation_options({"temperature": "nope", "top_p": True, "max_tokens": 20}) == {
        "max_tokens": 20
    }


def test_destructive_tool_requires_separate_confirmation_of_exact_target(tmp_path: Path) -> None:
    from aya.telegram.chat_store import TelegramChatStore

    call = {"name": "diary_delete", "arguments": {"entry_id": "entry-17"}}
    assert _unconfirmed_deletions(
        [{"role": "user", "content": "Delete entry-17"}], [call]
    ) == ["entry-17"]
    assert _unconfirmed_deletions(
        [{"role": "user", "content": "Confirm delete entry-17"}], [call]
    ) == ["entry-17"]
    store = TelegramChatStore(tmp_path / "chat.json")
    store.record_message(42, "Andrew", "inbound", "Please delete entry-17")
    store.record_message(
        42, "Aya", "outbound",
        "Confirm exact deletion target in a separate message before deletion: diary_delete: entry-17.",
    )
    store.record_message(42, "Andrew", "inbound", "Yes, confirm delete entry-17")
    assert _unconfirmed_deletions(
        [{"role": "user", "content": "Yes, confirm delete entry-17"}],
        [call],
        store.get(42),
    ) == []


def test_media_tool_uses_latest_path(tmp_path: Path, monkeypatch) -> None:

    import asyncio

    from PIL import Image
    import aya.media.processor as processor
    from aya.media import remember_path
    from aya.tools.runtime import MediaProcess

    monkeypatch.setattr(processor, "image_caption", lambda path, context="": "red circle")
    path = tmp_path / "latest.png"
    Image.new("RGB", (4, 4), "red").save(path)
    remember_path(path)
    result = asyncio.run(MediaProcess().run({}))
    assert result.success is True
    assert "red circle" in result.output


def test_photo_only_message_is_queued_with_visual_payload(tmp_path: Path) -> None:
    from PIL import Image

    from test_telegram_responder import build_responder

    image = tmp_path / "photo.png"
    Image.new("RGB", (8, 8), "red").save(image)

    responder, client, _ = build_responder(tmp_path)
    client.download_path = image
    message = {
        "@type": "updateNewMessage",
        "message": {
            "id": 77,
            "chat_id": 10,
            "is_outgoing": False,
            "sender_id": {"@type": "messageSenderUser", "user_id": 5},
            "content": {
                "@type": "messagePhoto",
                "photo": {"sizes": [{"photo": {"id": 123}}]},
            },
            "date": 1000,
        },
    }
    assert responder.handle_update(message) is True
    assert 10 in responder._pending
    prepared = responder._media_futures[77].result(timeout=15)
    assert prepared["note"].startswith("[photo]")
    assert prepared["note"].split()[-1].startswith("ima_")
    assert str(prepared["image_url"]).startswith("data:image/png;base64,")
    responder.stop(timeout=2)
